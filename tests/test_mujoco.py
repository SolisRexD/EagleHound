import json
import math
from contextlib import closing

import pytest

from eaglehound.__main__ import ROOT, Demo
from eaglehound.core import Trajectory, Waypoint
from eaglehound.experiment import Experiment, Task
from eaglehound.harness import run

pytestmark = pytest.mark.simulation


@pytest.fixture
def room():
    pytest.importorskip("mujoco")
    from sim.mujoco import Room

    with closing(Room()) as env:
        yield env


def move(*points):
    return Trajectory(
        action="trajectory",
        waypoints=tuple(Waypoint(x=x, y=y, z=z, yaw=yaw) for x, y, z, yaw in points),
    )


def test_demo_with_rendered_evidence(tmp_path, room):
    from sim.mujoco import Inspector

    annotation = Task.model_validate_json((ROOT / "tasks/table.json").read_bytes())
    exp = Experiment(tmp_path, Inspector(room), annotation)
    result = run(
        room,
        Demo(ROOT / "sim/mujoco/demo.json"),
        exp,
        task=annotation.task,
        prompt="test",
        max_turns=4,
        seconds=60,
        metadata={"mode": "scripted"},
    )
    assert result["success"] and result["initially_hidden"] and result["translated"]
    assert result["turns"] == 4
    assert room.get_state().motion == "stopped"
    assert (exp.path / "1.png").read_bytes() != (exp.path / "2.png").read_bytes()
    assert json.loads((exp.private / "4.json").read_text())["distance_m"] == pytest.approx(0.95)
    assert (exp.path / "index.html").is_file()


def test_duplicate_old_invalid_stopped(room):
    action = move((0.5, 0, 0, 0))
    first = room.observe()
    second = room.observe()
    assert room.execute(action, frame_id=first.frame_id).status == "rejected"
    assert room.execute(action, frame_id=second.frame_id).status == "completed"
    assert room.execute(action, frame_id=second.frame_id).status == "rejected"
    for bad in [move((0, 0, 1, 0)), move((0, 0, 0, 4)), move((0.85, 0, 0, 0), (0, 0, 0, 0))]:
        assert room.execute(bad, frame_id=room.observe().frame_id).status == "rejected"
    active = room.observe()
    room.stop()
    assert room.execute(action, frame_id=active.frame_id).status == "rejected"
    assert room.get_state().odometry.x == pytest.approx(0.5)


def test_collision_returns_last_valid_pose(room):
    action = move((1, 0, 0, 0))
    assert room.execute(action, frame_id=room.observe().frame_id).status == "completed"
    outcome = room.execute(action, frame_id=room.observe().frame_id)
    assert outcome.status == "blocked"
    assert 0 < outcome.actual[-1].x < 1
    assert room.get_state().odometry.x == pytest.approx(1 + outcome.actual[-1].x)
    # Door plane at y=1.90 m minus the 0.20 m robot radius.
    clearance = 1.90 - 0.20 - room.get_state().odometry.x
    assert 0 <= clearance <= room.config["step_m"] + 1e-6


def test_all_points_use_one_frame(room):
    action = move((0.25, 0, 0, -math.pi / 2), (0.5, 0.25, 0, 0))
    result = room.execute(action, frame_id=room.observe().frame_id)
    assert result.status == "completed"
    pose = room.get_state().odometry
    assert (pose.x, pose.y, pose.yaw) == pytest.approx((0.5, 0.25, 0))


def test_reobserve_clips_after_validation_and_discards_remainder():
    pytest.importorskip("mujoco")
    from sim.mujoco import Room

    with closing(Room(reobserve_m=0.5, reobserve_deg=60)) as room:
        invalid = move((1, 0, 0, 0), (0, 0, 0, 0))
        assert room.execute(invalid, frame_id=room.observe().frame_id).status == "rejected"
        assert room.get_state().odometry.x == 0
        command = move((0.25, 0, 0, 0), (0.25, 0.5, 0, 1))
        outcome = room.execute(command, frame_id=room.observe().frame_id)
        assert outcome.status == "reobserve" and len(outcome.actual) == 2
        end = outcome.actual[-1]
        assert (end.x, end.y, end.yaw) == pytest.approx((0.25, 0.25, 0.5))
        frame = room.observe()
        assert frame.state.odometry == end
        turn = move((0, 0, 0, math.pi / 6), (0, 0, 0, -math.pi / 3))
        result = room.execute(turn, frame_id=frame.frame_id)
        assert result.status == "reobserve"
        assert result.actual[-1].yaw == pytest.approx(0)
        assert room.get_state().odometry.x == pytest.approx(0.25)
        rounded = room.execute(move((0, 0, 0, 1.0472)), frame_id=room.observe().frame_id)
        assert rounded.status == "completed"
        assert rounded.actual[-1].yaw == pytest.approx(math.pi / 3, abs=1e-12)


def test_no_odometry_keeps_scoring_and_measured_translation_private(tmp_path):
    pytest.importorskip("mujoco")
    from sim.mujoco import Inspector, Room

    with closing(Room(odometry=False)) as room:
        task = Task.model_validate_json((ROOT / "tasks/table.json").read_bytes())
        exp = Experiment(tmp_path, Inspector(room), task)
        result = run(
            room,
            Demo(ROOT / "sim/mujoco/demo.json"),
            exp,
            task=task.task,
            prompt="test",
            max_turns=4,
            seconds=60,
            metadata={"mode": "scripted"},
        )
        assert result["success"] and result["translated"]
        assert all(json.loads(row["context"])["state"]["odometry"] is None for row in exp.events)
        assert all(row["feedback"]["actual"] is None for row in exp.events[:-1])


def test_live_cancel_retains_actual_prefix_and_requires_fresh_frame(room):
    action = move((1, 0, 0, 0))
    first = room.observe()
    assert room.start_motion(action, frame_id=first.frame_id, tick_s=0.25) is None
    assert room.advance() is None
    current = room.observe()
    assert current.state.motion == "moving" and 0 < current.state.odometry.x < 1
    assert room.execute(action, frame_id=current.frame_id).reason == "busy"
    result = room.cancel_motion()
    assert result.status == "interrupted" and result.actual[-1] == current.state.odometry
    assert room.get_state().motion == "idle"
    assert room.execute(action, frame_id=current.frame_id).status == "rejected"
    zero = move((0, 0, 0, 0))
    assert room.execute(zero, frame_id=room.observe().frame_id).status == "rejected"
    assert room.get_state().odometry == current.state.odometry


def test_slow_camera_still_checks_contacts(room):
    action = move((1.5, 0, 0, 0))
    assert room.execute(action, frame_id=room.observe().frame_id).status == "completed"
    assert room.start_motion(action, frame_id=room.observe().frame_id, tick_s=2) is None
    result = room.advance()
    assert result.status == "blocked"
    assert 0 < result.actual[-1].x < 0.21
    assert room.get_state().motion == "idle"


@pytest.mark.parametrize("sign", [1, -1])
def test_half_turn_decimal_rounding_preserves_direction(room, sign):
    too_far = move((0, 0, 0, sign * 3.142))
    assert room.execute(too_far, frame_id=room.observe().frame_id).status == "rejected"
    action = move((0, 0, 0, sign * 3.1416))
    assert room.start_motion(action, frame_id=room.observe().frame_id, tick_s=1) is None
    assert room.advance() is None
    assert room.get_state().odometry.yaw == pytest.approx(sign * math.pi / 2)
    result = room.advance()
    assert result.status == "completed"
    assert result.actual[-1].yaw == pytest.approx(sign * math.pi)
