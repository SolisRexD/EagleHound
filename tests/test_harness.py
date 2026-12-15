import json

import pytest

from eaglehound.core import Capabilities, Feedback, Observation, State, Waypoint
from eaglehound.experiment import Experiment, Measurement, Task
from eaglehound.harness import run
from eaglehound.model import ModelError, Reply

MOVE = '{"action":"trajectory","waypoints":[{"x":1,"y":0,"z":0,"yaw":0}]}'
DONE = '{"action":"finish","result":"found","reason":"<script>"}'


class FakeEnvironment:
    def __init__(self):
        self.frame = 0
        self.executed = []
        self.stopped = False

    def capabilities(self):
        return Capabilities(
            description="test",
            max_path_m=1,
            max_waypoints=2,
            allows_vertical_motion=False,
            provides_odometry=True,
        )

    def observe(self):
        self.frame += 1
        state = State(odometry=Waypoint(x=0, y=0, z=0, yaw=0), motion="idle")
        return Observation(self.frame, state, b"camera")

    def execute(self, trajectory, *, frame_id):
        self.executed.append(frame_id)
        return Feedback(status="blocked", reason="obstacle", actual=())

    def stop(self):
        self.stopped = True


class Private:
    def measure(self, frame_id, target):
        assert target == "private_object"
        return Measurement(0.8, 0.0)

    def overview(self):
        return b"privileged"

    def trajectory(self):
        return None


class Script:
    name = "test"

    def __init__(self, *outputs):
        self.outputs = iter(outputs)
        self.calls = []

    def complete(self, instructions, context, png, timeout):
        assert png == b"camera"
        assert all(
            key not in context
            for key in [
                "private_object",
                "visible_fraction",
                "distance_m",
                "privileged",
                "annotation",
            ]
        )
        self.calls.append(json.loads(context) if context.startswith("{") else context)
        item = next(self.outputs)
        if isinstance(item, BaseException):
            raise item
        return Reply(item, "served")


def episode(tmp_path, model, turns=3, *, journal=False):
    env = FakeEnvironment()
    annotation = Task(
        task="find it", target="private_object", max_distance_m=1, min_visible_fraction=0.1
    )
    experiment = Experiment(tmp_path, Private(), annotation)
    result = run(
        env,
        model,
        experiment,
        task=annotation.task,
        prompt="test",
        max_turns=turns,
        seconds=20,
        metadata={"annotation": "private_object"},
        journal=journal,
    )
    assert env.stopped
    return result, env, experiment


def test_recovery_feedback_false_positive_and_evidence(tmp_path):
    model = Script("bad json", MOVE, DONE)
    result, env, exp = episode(tmp_path, model)
    assert result["termination"] == "found" and not result["success"]
    assert env.executed == [2]
    assert "error" in model.calls[1]["history"][0]
    assert model.calls[2]["history"][-1]["feedback"]["status"] == "blocked"
    assert (exp.path / "1.png").read_bytes() == b"camera"
    assert (exp.private / "1.png").read_bytes() == b"privileged"
    assert "<script>" not in (exp.path / "index.html").read_text(encoding="utf8")
    assert len((exp.path / "steps.jsonl").read_text(encoding="utf8").splitlines()) == 3


@pytest.mark.parametrize(
    ("output", "termination"),
    [
        (ModelError("HTTP 401"), "model_error"),
        (KeyboardInterrupt(), "interrupted"),
        ("invalid", "step_limit"),
        (DONE.replace("found", "failed"), "failed"),
    ],
)
def test_stops_on_exit(tmp_path, output, termination):
    result, env, _ = episode(tmp_path, Script(output), 1)
    assert result["termination"] == termination
    assert not result["success"] and not env.executed


def test_late_decision_never_moves(tmp_path, monkeypatch):
    ticks = iter([0, 1, 2, 23, 24, 25])
    monkeypatch.setattr("eaglehound.harness.monotonic", lambda: next(ticks))
    result, env, _ = episode(tmp_path, Script(MOVE))
    assert result["termination"] == "time_limit" and not env.executed


def test_journal_carries_observations_but_not_malformed_plans(tmp_path):
    note = "看到蓝色箱子，下一步检查其左侧。"
    model = Script("不应保留此行\n" + MOVE + DONE, note + "\n" + MOVE, "无法确认\n" + DONE)
    result, env, exp = episode(tmp_path, model, journal=True)
    assert env.executed == [2] and result["termination"] == "found"
    assert "不应保留此行" not in model.calls[1] and "未执行" in model.calls[1]
    assert note in model.calls[2] and "blocked" in model.calls[2] and "obstacle" in model.calls[2]
    assert "#2 (0.00, 0.00, 0.00)" in model.calls[2] and "当前 #3" in model.calls[2]
    assert exp.events[1]["note"] == note


@pytest.mark.parametrize("invalid", [MOVE, MOVE + "\n" + MOVE, "x" * 301 + "\n" + MOVE])
def test_journal_requires_one_note_and_one_command(tmp_path, invalid):
    _, env, exp = episode(tmp_path, Script(invalid), turns=1, journal=True)
    assert not env.executed and exp.events[0]["error_kind"] == "invalid_decision"


def test_note_without_command_retained_as_unexecuted(tmp_path):
    model = Script("柜门左侧是空墙，打算转向。", "再次观察。\n" + MOVE)
    _, env, exp = episode(tmp_path, model, turns=2, journal=True)
    assert env.executed == [2] and "decision" not in exp.events[0]
    assert "柜门左侧是空墙，打算转向。｜未执行：仅收到记录，缺少动作" in model.calls[1]


@pytest.mark.parametrize(("end", "termination"), [(4, "model_error"), (21, "time_limit")])
def test_request_timeout_vs_episode_limit(tmp_path, monkeypatch, end, termination):
    ticks = iter([0, 1, 2, end, end, end])
    monkeypatch.setattr("eaglehound.harness.monotonic", lambda: next(ticks))
    result, env, exp = episode(tmp_path, Script(ModelError("ReadTimeout", "timeout")))
    assert not env.executed and result["termination"] == termination
    assert exp.events[0]["request_budget_s"] == 18
    assert "请求超时" in (exp.path / "index.html").read_text(encoding="utf8")
