"""One synchronous episode. Only explicitly constructed public fields go to the model."""

import json
from dataclasses import asdict
from time import monotonic

from pydantic import ValidationError

from .core import Environment, Finish, Observation, parse_decision
from .experiment import Experiment, dump
from .journal import journal_context, pose, request_summary, split_entry
from .model import Model, ModelError
from .spatial import spatial_context, view_key


def history_entry(obs: Observation, journal, spatial):
    entry = {"frame_id": obs.frame_id}
    if spatial:
        entry.update(view_key=view_key(obs), odometry=obs.state.odometry)
    elif journal:
        entry["pose"] = pose(obs.state.odometry)
    return entry


def context_for(task, caps, obs: Observation, history, journal, spatial=False):
    if spatial:
        return spatial_context(task, caps, obs, history)
    if journal:
        return journal_context(task, caps, obs, history)
    return json.dumps(
        {
            "task": task,
            "capabilities": caps,
            "frame_id": obs.frame_id,
            "state": obs.state.model_dump(),
            "history": history[-6:],
        },
        ensure_ascii=False,
    )


def parse_reply(event, entry, journal):
    command = event["text"]
    try:
        if journal:
            note, command = split_entry(command)
            if not command:
                event["note"] = entry["note"] = note
                raise ValueError("仅收到记录，缺少动作。请在记录下一行写一个动作 JSON。")
        decision = parse_decision(command)
    except ValueError as error:
        event["error_kind"] = "invalid_decision"
        if isinstance(error, ValidationError):
            issues = error.errors(include_input=False, include_url=False)
            event["error"] = "Invalid decision JSON. " + str(issues)
        else:
            event["error"] = str(error)
        entry["error"] = event["error"][:400]
        return None
    if journal:
        event["note"] = entry["note"] = note
        if not isinstance(decision, Finish):
            entry["request"] = request_summary(decision)
    event["decision"] = decision.model_dump()
    return decision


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
    spatial: bool = False,
) -> dict:
    journal = journal or spatial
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
            "spatial": spatial,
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
            context = context_for(task, caps, obs, history, journal, spatial)
            event = {"frame_id": obs.frame_id, "context": context}
            entry = history_entry(obs, journal, spatial)
            if journal:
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
                decision = parse_reply(event, entry, journal)
                if decision is None:
                    history.append(entry)
                    continue
                if isinstance(decision, Finish):
                    termination = decision.result
                    break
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
