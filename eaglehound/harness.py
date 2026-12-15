"""One synchronous episode. Only explicitly constructed public fields go to the model."""

import json
from dataclasses import asdict
from time import monotonic

from pydantic import ValidationError

from .core import Environment, Finish, parse_decision
from .experiment import Experiment, dump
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
            "capabilities": caps,
            "max_turns": max_turns,
            "seconds": seconds,
        },
    )
    start = monotonic()
    history = []
    moved = False
    termination = "error"
    try:
        for _ in range(max_turns):
            if monotonic() - start >= seconds:
                termination = "time_limit"
                break
            obs = env.observe()
            experiment.observe(obs.frame_id, obs.rgb_png)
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
            try:
                before = monotonic()
                remaining = seconds - (before - start)
                if remaining <= 0:
                    termination = "time_limit"
                    break
                try:
                    reply = model.complete(prompt, context, obs.rgb_png, remaining)
                except ModelError as error:
                    event["error"] = str(error)
                    termination = "model_error"
                    break
                finally:
                    event["inference_s"] = round(monotonic() - before, 4)
                event.update(asdict(reply))
                if monotonic() - start >= seconds:
                    termination = "time_limit"
                    break
                try:
                    decision = parse_decision(reply.text)
                except ValidationError as error:
                    issues = error.errors(include_input=False, include_url=False)
                    event["error"] = str(issues)
                    history.append({"error": "Invalid decision JSON. " + event["error"][:400]})
                    continue
                event["decision"] = decision.model_dump()
                if isinstance(decision, Finish):
                    termination = decision.result
                    break
                before = monotonic()
                feedback = env.execute(decision, frame_id=obs.frame_id)
                event["execution_s"] = round(monotonic() - before, 4)
                event["feedback"] = feedback.model_dump()
                moved |= any(abs(p.x) + abs(p.y) > 1e-6 for p in feedback.actual)
                history.append(
                    {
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
        result = experiment.finish(termination, monotonic() - start, moved)
    return result
