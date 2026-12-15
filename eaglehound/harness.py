"""One synchronous episode. Only explicitly constructed public fields go to the model."""

import json
from dataclasses import asdict
from time import monotonic

from pydantic import ValidationError

from .core import Environment, Finish, parse_decision
from .experiment import Experiment, dump
from .journal import journal_context, pose, request_summary, split_entry
from .model import Model, ModelError


def run(
    env: Environment,
    model: Model,
    experiment: Experiment,
    *,
    task: str,
    prompt: str,
    max_turns: int,
    seconds: float,
    metadata: dict,
    journal: bool = False,
) -> dict:
    if experiment.task and experiment.task.task != task:
        raise ValueError("Task annotation does not match the requested task")
    caps = env.capabilities().model_dump()
    dump(
        experiment.path / "run.json",
        {
            **metadata,
            "task": task,
            "requested_model": model.name,
            "instructions": prompt,
            "journal": journal,
            "capabilities": caps,
            "max_turns": max_turns,
            "seconds": seconds,
        },
    )
    start = monotonic()
    history = []
    termination = "error"
    try:
        for _ in range(max_turns):
            if monotonic() - start >= seconds:
                termination = "time_limit"
                break
            obs = env.observe()
            experiment.observe(obs.frame_id, obs.rgb_png)
            if journal:
                context = journal_context(task, caps, obs, history)
            else:
                context = json.dumps(
                    {
                        "task": task,
                        "capabilities": caps,
                        "frame_id": obs.frame_id,
                        "state": obs.state.model_dump(),
                        "history": history[-6:],
                    },
                    ensure_ascii=False,
                )
            event = {"frame_id": obs.frame_id, "context": context}
            entry = {}
            if journal:
                entry = {"frame_id": obs.frame_id, "pose": pose(obs.state.odometry)}
                event["state"] = obs.state.model_dump()
            try:
                before = monotonic()
                remaining = seconds - (before - start)
                if remaining <= 0:
                    termination = "time_limit"
                    break
                event["request_budget_s"] = round(remaining, 4)
                try:
                    reply = model.complete(prompt, context, obs.rgb_png, remaining)
                except ModelError as error:
                    event["error"] = str(error)
                    event["error_kind"] = error.kind
                    termination = "time_limit" if monotonic() - start >= seconds else "model_error"
                    break
                finally:
                    event["inference_s"] = round(monotonic() - before, 4)
                event.update(asdict(reply))
                if monotonic() - start >= seconds:
                    event["error_kind"] = "late_reply"
                    event["error"] = "Reply arrived after the episode deadline. No action executed."
                    termination = "time_limit"
                    break
                try:
                    command = reply.text
                    if journal:
                        note, command = split_entry(reply.text)
                        if not command:
                            event["note"] = entry["note"] = note
                            raise ValueError(
                                "仅收到记录，缺少动作。请在记录下一行写一个动作 JSON。"
                            )
                    decision = parse_decision(command)
                except ValueError as error:
                    event["error_kind"] = "invalid_decision"
                    if isinstance(error, ValidationError):
                        issues = error.errors(include_input=False, include_url=False)
                        event["error"] = "Invalid decision JSON. " + str(issues)
                    else:
                        event["error"] = str(error)
                    history.append({**entry, "error": event["error"][:400]})
                    continue
                if journal:
                    event["note"] = entry["note"] = note
                event["decision"] = decision.model_dump()
                if isinstance(decision, Finish):
                    termination = decision.result
                    break
                if journal:
                    entry["request"] = request_summary(decision)
                before = monotonic()
                feedback = env.execute(decision, frame_id=obs.frame_id)
                event["execution_s"] = round(monotonic() - before, 4)
                event["feedback"] = feedback.model_dump()
                history.append(
                    {
                        **entry,
                        "frame_id": obs.frame_id,
                        "decision": event["decision"],
                        "feedback": event["feedback"],
                    }
                )
                if feedback.status == "interrupted":
                    termination = "interrupted"
                    break
            finally:
                experiment.record(event)
        else:
            termination = "step_limit"
    except KeyboardInterrupt:
        termination = "interrupted"
    finally:
        env.stop()
        result = experiment.finish(termination, monotonic() - start)
    return result
