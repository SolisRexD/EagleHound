"""Use deterministic camera ticks; never wait on a real model or the wall clock."""

import asyncio
import json

import pytest

from eaglehound.core import Capabilities, Feedback, Observation, State
from eaglehound.experiment import Experiment, Measurement, Task
from eaglehound.live import Camera, LiveSettings, run_live, select_frames
from eaglehound.model import ModelError, Reply

MOVE = '{"action":"trajectory","waypoints":[{"x":1,"y":0,"z":0,"yaw":0}]}'
DONE = '{"action":"finish","result":"found","reason":"seen"}'
PAUSE = '{"action":"pause","observation":"new object"}'
GO = '{"action":"continue","observation":"empty"}'


class World:
    frame = position = 0
    moving = stopped = changed = False

    def capabilities(self):
        return Capabilities(
            description="test", max_path_m=1, max_waypoints=2, allows_vertical_motion=False
        )

    def observe(self):
        self.frame += 1
        rgb = b"new frame" if self.changed and self.frame == 2 else str(self.position).encode()
        state = State(motion="moving" if self.moving else "idle")
        return Observation(self.frame, state, rgb)

    def start_motion(self, trajectory, *, frame_id, tick_s):
        assert not self.moving and frame_id == self.frame
        self.moving = True

    def advance(self):
        assert self.moving
        self.position += 1
        if self.position == 8:
            self.moving = False
            return Feedback(status="completed", reason="")

    def cancel_motion(self):
        assert self.moving
        self.moving = False
        return Feedback(status="interrupted", reason="cancelled")

    def stop(self):
        assert not self.moving
        self.stopped = True

    def measure(self, frame_id, target):
        assert target == "private-label" and frame_id == self.frame
        return Measurement(0.8, 0.5 if self.position else 0)

    def overview(self):
        return b"private"

    def trajectory(self):
        return None


class Model:
    name = "test"

    def __init__(self, *items):
        self.items = iter(items)
        self.calls = []
        self.cancelled = False

    async def decide(self, instructions, context, images, timeout):
        assert "private" not in context and b"private" not in images
        self.calls.append((context, images))
        value = next(self.items)
        if value is None:
            try:
                await asyncio.Future()
            finally:
                self.cancelled = True
        if isinstance(value, ModelError):
            raise value
        return Reply(value, self.name)


@pytest.fixture
def episode(monkeypatch, tmp_path):
    clock = 0

    async def tick(self, deadline):
        nonlocal clock
        clock += 0.1
        await asyncio.sleep(0)
        if clock >= deadline:
            raise TimeoutError

    monkeypatch.setattr(Camera, "tick", tick)
    monkeypatch.setattr("eaglehound.live.monotonic", lambda: clock)

    def run(
        model, *, monitor=None, seconds=20, journal=False, spatial=False, changed=False, **config
    ):
        env = World()
        env.changed = changed
        task = Task(task="find", target="private-label", max_distance_m=1, min_visible_fraction=0.1)
        exp = Experiment(tmp_path, env, task)
        result = asyncio.run(
            run_live(
                env,
                model,
                exp,
                task=task.task,
                prompt="task",
                metadata={},
                journal=journal,
                spatial=spatial,
                seconds=seconds,
                max_turns=2,
                watch_prompt="monitor",
                watch_model=monitor,
                settings=LiveSettings(fps=10, watch_after_s=0.2 if monitor else None, **config),
            )
        )
        assert env.stopped
        return env, exp, result

    return run


def test_uniform_input_and_replay(episode):
    assert select_frames(range(7), 1) == [6]
    model = Model(MOVE, DONE)
    env, exp, result = episode(model, images=3)
    assert result["success"] and env.position == 8
    context, images = model.calls[1]
    assert images == (b"0", b"4", b"8")
    assert json.loads(context)["history"][-1]["feedback"]["actual"] is None
    assert exp.events[1]["inputs"][-1]["frame_id"] == exp.events[1]["frame_id"]
    assert tuple((exp.path / f["file"]).read_bytes() for f in exp.events[1]["inputs"]) == images
    frames = list(map(json.loads, (exp.path / "frames.jsonl").read_bytes().splitlines()))
    assert sum(f["phase"] == "moving" for f in frames) == 8
    assert frames[0]["file"] == frames[1]["file"]
    assert "第一人称连续回放" in (exp.path / "index.html").read_text(encoding="utf8")


@pytest.mark.parametrize("spatial", [False, True])
def test_monitor_only_pauses_its_own_motion_and_reobserves(episode, spatial):
    monitor = Model(GO, PAUSE)
    planner = Model("scan\n" + MOVE, "check\n" + DONE)
    env, exp, result = episode(planner, monitor=monitor, journal=not spatial, spatial=spatial)
    assert env.position == 4 and result["success"]
    assert [images for _, images in monitor.calls] == [(b"1", b"2"), (b"3", b"4")]
    first = exp.events[0]
    assert first["pause"] == "watch" and first["feedback"]["status"] == "interrupted"
    assert first["checks"][-1]["verdict"]["observation"] == "new object"
    context, images = planner.calls[1]
    assert "new object" in context and images[-1] == b"4"
    assert ("执行：中断" if spatial else "interrupted") in context
    assert exp.events[1]["state"]["motion"] == "idle"


@pytest.mark.parametrize("reply", [None, MOVE, ModelError("HTTP 503")])
def test_late_or_invalid_monitor_cannot_steer(episode, reply):
    monitor = Model(reply)
    env, exp, result = episode(Model(MOVE, DONE), monitor=monitor)
    assert env.position == 8 and len(monitor.calls) == 1 and result["success"]
    (check,) = exp.events[0]["checks"]
    if reply is None:
        assert monitor.cancelled and check["discarded"] == "motion_ended"
    else:
        assert "error" in check and "verdict" not in check


@pytest.mark.parametrize("changed", [True, False])
def test_stale_request_is_cancelled_without_motion(episode, changed):
    model = Model(None, DONE)
    env, exp, result = episode(model, changed=changed, max_age_s=0.25)
    assert model.cancelled and exp.events[0]["error_kind"] == "stale_observation"
    assert env.position == 0 and not result["success"]
    assert "decision" not in exp.events[0]


def test_deadline_interrupts_motion_and_inference(episode):
    monitor = Model(None)
    env, exp, result = episode(Model(MOVE), seconds=0.55, monitor=monitor)
    assert monitor.cancelled and result["termination"] == "time_limit"
    assert env.position == 4 and exp.events[0]["feedback"]["status"] == "interrupted"
    planner = Model(None)
    env, exp, result = episode(planner, seconds=0.25)
    assert planner.cancelled and env.position == 0 and result["termination"] == "time_limit"
    assert exp.events[0]["error_kind"] == "time_limit"


def test_invalid_command_and_network_failure(episode):
    env, exp, result = episode(Model("bad", ModelError("ReadTimeout", "timeout")))
    assert env.position == 0 and result["termination"] == "model_error"
    assert [e["error_kind"] for e in exp.events] == ["invalid_decision", "timeout"]
