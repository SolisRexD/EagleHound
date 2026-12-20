"""Fixed-step camera and motion on the owning thread, cancellable inference off the clock."""

import asyncio
import json
from collections import deque
from dataclasses import asdict, dataclass
from time import monotonic
from typing import Literal

from pydantic import Field

from .core import Finish, LiveEnvironment, Observation, Record
from .experiment import Experiment, dump
from .harness import context_for, history_entry, parse_reply
from .model import ClipModel, ModelError


class LiveSettings(Record):
    fps: int = Field(default=24, ge=1, le=60)
    speed: float = Field(default=1.0, gt=0, le=20)
    images: int = Field(default=7, ge=1, le=16)
    incremental: bool = False
    max_age_s: float = Field(default=30.0, gt=0)
    watch_after_s: float | None = Field(default=None, gt=0)


class Watch(Record):
    action: Literal["pause", "continue"]
    observation: str = Field(default="", max_length=300)


@dataclass(frozen=True)
class Sample:
    obs: Observation
    file: str
    elapsed: float


def select_frames(samples, count, *, latest=False):
    """Select either the latest samples or uniform samples including both ends."""
    if count == 1:
        return [samples[-1]]
    if latest:
        return list(samples)[-count:]
    if len(samples) <= count:
        return list(samples)
    return [samples[round(i * (len(samples) - 1) / (count - 1))] for i in range(count)]


class Camera:
    def __init__(self, env, path, settings, view):
        self.env = env
        self.path = path
        self.settings = settings
        self.view = view
        self.start = monotonic()
        self.next_tick = self.start
        self.last = None
        self.buffer = deque(maxlen=10 * settings.fps + 1)
        (path / "camera").mkdir()
        self.log = (path / "frames.jsonl").open("w", encoding="utf8")

    def capture(self, phase):
        obs = self.env.observe()
        elapsed = monotonic() - self.start
        if self.last is None or self.last.obs.rgb_png != obs.rgb_png:
            file = f"camera/{obs.frame_id}.png"
            (self.path / file).write_bytes(obs.rgb_png)
        else:
            file = self.last.file
        self.last = Sample(obs, file, elapsed)
        record = {"frame_id": obs.frame_id, "at_s": round(elapsed, 5), "file": file, "phase": phase}
        self.log.write(json.dumps(record) + "\n")
        if self.view:
            self.view.update(obs, phase, elapsed)
        return self.last

    async def tick(self, deadline):
        period = 1 / (self.settings.fps * self.settings.speed)
        self.next_tick = max(self.next_tick + period, monotonic())
        await asyncio.sleep(max(0, min(self.next_tick, deadline) - monotonic()))
        if monotonic() >= deadline:
            raise TimeoutError


async def request(model, prompt, event, frames, deadline):
    event["inputs"] = [
        {"frame_id": s.obs.frame_id, "file": s.file, "at_s": round(s.elapsed, 5)} for s in frames
    ]
    images = tuple(s.obs.rgb_png for s in frames)
    start = monotonic()
    remaining = deadline - start
    event["request_budget_s"] = round(max(0, remaining), 4)
    if remaining <= 0:
        raise TimeoutError
    try:
        reply = await model.decide(prompt, event["context"], images, remaining)
        event.update(asdict(reply))
    except ModelError as exc:
        event.update(error=str(exc), error_kind=exc.kind)
        raise
    finally:
        event["inference_s"] = round(monotonic() - start, 4)


async def discard(pending):
    if pending is not None:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def decide(camera, model, prompt, event, deadline):
    anchor = camera.last
    frames = select_frames(
        camera.buffer, camera.settings.images, latest=camera.settings.incremental
    )
    pending = asyncio.create_task(request(model, prompt, event, frames, deadline))
    try:
        while not pending.done():
            await camera.tick(deadline)
            latest = camera.capture("deciding").obs
            age = monotonic() - camera.start - anchor.elapsed
            event["observation_age_s"] = round(age, 4)
            if monotonic() >= deadline:
                raise TimeoutError
            # Only the stationary static simulator can refresh an observation like this.
            # A transient change also invalidates the request, even if the view returns.
            if (
                age > camera.settings.max_age_s
                or latest.rgb_png != anchor.obs.rgb_png
                or latest.state != anchor.obs.state
                or latest.state.motion != "idle"
            ):
                event.update(
                    error_kind="stale_observation", error="画面、状态已变化或观测已过期，未执行。"
                )
                return False
        await pending
    finally:
        await discard(pending)
    event["execution_frame_id"] = camera.last.obs.frame_id
    return True


async def move(camera, model, watch_prompt, task, decision, event, deadline):
    """One in-flight check, no backlog. It may only pause its own finite motion."""
    env, settings = camera.env, camera.settings
    start = monotonic()
    camera.buffer.clear()
    camera.buffer.append(camera.last)
    result = env.start_motion(decision, frame_id=camera.last.obs.frame_id, tick_s=1 / settings.fps)
    monitor = None
    ticks = 0
    last_check = 0
    interval = settings.watch_after_s
    try:
        while result is None:
            await camera.tick(deadline)
            if camera.view and camera.view.brake:
                camera.view.brake = False
                result = env.cancel_motion()
                event["pause"] = "operator"
                break
            if monitor and monitor.done():
                check = event["checks"][-1]
                try:
                    await monitor
                    age = monotonic() - camera.start - check["inputs"][-1]["at_s"]
                    check["observation_age_s"] = round(age, 4)
                    if age > settings.max_age_s:
                        check["discarded"] = "stale"
                    else:
                        verdict = Watch.model_validate_json(check["text"])
                        if verdict.action == "pause" and not verdict.observation.strip():
                            raise ValueError("Missing pause observation")
                        check["verdict"] = verdict.model_dump()
                        if verdict.action == "pause":
                            result = env.cancel_motion()
                            event["pause"] = "watch"
                except ModelError as exc:
                    if settings.incremental:
                        event.update(error=str(exc), error_kind=exc.kind)
                        raise
                    interval = None  # No repeated failed requests during this motion.
                except ValueError:
                    check["error"] = "Invalid monitor response"
                    interval = None
                monitor = None
                if result is not None:
                    break
            result = env.advance()
            ticks += 1
            camera.buffer.append(camera.capture("moving"))
            if (
                result is None
                and interval is not None
                and monitor is None
                and (ticks - last_check) / settings.fps >= interval
            ):
                check = {"context": task}
                event.setdefault("checks", []).append(check)
                # Only images acquired since the previous request. Drop intermediate
                # frames rather than queueing calls when the model is slower than RGB.
                fresh = list(camera.buffer)[-(ticks - last_check) :]
                # Keep the monitor's vision prefill small: a pair gives change and direction.
                frames = select_frames(fresh, min(2, settings.images), latest=settings.incremental)
                monitor = asyncio.create_task(request(model, watch_prompt, check, frames, deadline))
                last_check = ticks
    finally:
        if result is None:
            result = env.cancel_motion()
        event["feedback"] = result.model_dump()
        event["execution_s"] = round(monotonic() - start, 4)
        event["motion_ticks"] = ticks
        if monitor:
            event["checks"][-1]["discarded"] = "motion_ended"
            await discard(monitor)
    if result.status == "rejected":
        camera.buffer.clear()
    if result.status in ("interrupted", "rejected"):
        camera.buffer.append(camera.capture("paused"))
    return result


async def run_live(
    env: LiveEnvironment,
    model: ClipModel,
    experiment: Experiment,
    *,
    task: str,
    prompt: str,
    max_turns: int,
    seconds: float,
    metadata: dict,
    journal: bool,
    settings: LiveSettings,
    spatial: bool = False,
    watch_prompt: str = "",
    watch_model: ClipModel | None = None,
    view=None,
):
    journal = journal or spatial
    if experiment.task and experiment.task.task != task:
        raise ValueError("Task annotation does not match the requested task")
    if settings.watch_after_s and not watch_prompt:
        raise ValueError("A monitor prompt is required")
    watch_model = watch_model or model
    caps = env.capabilities().model_dump()
    dump(
        experiment.path / "run.json",
        {
            **metadata,
            "live": settings.model_dump(),
            "task": task,
            "capabilities": caps,
            "requested_model": model.name,
            "instructions": prompt,
            "watch_prompt": watch_prompt,
            "watch_model": watch_model.name if settings.watch_after_s else None,
            "journal": journal,
            "spatial": spatial,
            "max_turns": max_turns,
            "seconds": seconds,
        },
    )
    camera = Camera(env, experiment.path, settings, view)
    deadline = camera.start + seconds
    history = []
    termination = "error"
    try:
        camera.buffer.append(camera.capture("start"))
        for _ in range(max_turns):
            if monotonic() >= deadline:
                raise TimeoutError
            obs = camera.last.obs
            experiment.observe(obs.frame_id, obs.rgb_png)
            recent = history[-1:] if settings.incremental else history
            context = context_for(task, caps, obs, recent, journal, spatial)
            event = {"frame_id": obs.frame_id, "context": context, "state": obs.state.model_dump()}
            entry = history_entry(obs, journal, spatial)
            try:
                fresh = await decide(camera, model, prompt, event, deadline)
                if not fresh:
                    entry["error"] = event["error"]
                    camera.buffer.clear()
                    camera.buffer.append(camera.last)
                    history.append(entry)
                    continue
                decision = parse_reply(event, entry, journal)
                if decision is None:
                    history.append(entry)
                    camera.buffer[-1] = camera.last
                    continue
                if isinstance(decision, Finish):
                    termination = decision.result
                    break
                if monotonic() >= deadline:
                    raise TimeoutError
                result = await move(
                    camera, watch_model, watch_prompt, task, decision, event, deadline
                )
                entry.update(decision=event["decision"], feedback=event["feedback"])
                if event.get("pause") == "watch":
                    entry["watch_note"] = event["checks"][-1]["verdict"]["observation"]
                history.append(entry)
                if result.status == "interrupted" and "pause" not in event:
                    termination = "interrupted"
                    break
            except TimeoutError:
                event.update(error_kind="time_limit", error="整局时间用尽，已停止。")
                raise
            except ModelError:
                termination = "time_limit" if monotonic() >= deadline else "model_error"
                break
            finally:
                experiment.record(event)
        else:
            termination = "step_limit"
    except TimeoutError:
        termination = "time_limit"
    except (asyncio.CancelledError, KeyboardInterrupt):
        termination = "interrupted"
    finally:
        env.stop()
        camera.log.close()
        if view:
            view.close()
        report = experiment.finish(termination, monotonic() - camera.start)
    return report
