import math

from eaglehound.core import Observation, State, Waypoint
from eaglehound.harness import history_entry
from eaglehound.spatial import motion_record, relative_view, spatial_context


def point(x=0, y=0, yaw=0):
    return Waypoint(x=x, y=y, z=0, yaw=yaw)


def observation(i, rgb, pose=None):
    return Observation(i, State(motion="idle", odometry=pose), rgb)


def entry(obs, actual=None, status="completed"):
    return {
        **history_entry(obs, True, True),
        "note": f"视角记录{obs.frame_id}。",
        "decision": {"waypoints": [point(y=-0.5, yaw=math.pi / 2).model_dump()]},
        "feedback": {"status": status, "actual": actual, "reason": ""},
    }


def test_request_is_not_a_measurement():
    first = observation(1, b"initial")
    row = entry(first)
    text = spatial_context("任务", {}, observation(2, b"other"), [row])
    assert "请求：向右0.5米，左转90°" in text
    assert "实际位移与转角未知" in text and "位姿未知" in text
    assert "机位相对现在" not in text and "图像与" not in text
    assert "未执行任何一段" in motion_record(entry(first, [], "rejected"))
    measured = entry(first, [point(y=-0.1).model_dump()], "blocked")
    assert "遇阻。实测：向右0.1米，朝向不变" in motion_record(measured)


def test_body_frame_transform_handles_translation_and_crossing_pi():
    # Now facing left of the starting direction, the initial position is to our left.
    assert relative_view(point(), point(x=1, yaw=math.pi / 2)) == (
        "当时机位相对现在：向左1米，朝向比现在偏右90°"
    )
    old = point(yaw=math.radians(-175))
    now = point(yaw=math.radians(175))
    assert "偏左10°" in relative_view(old, now)
    assert "原地，与现在同向" in relative_view(now, now)


def test_earlier_repeated_view_is_recalled_without_localizing_it():
    rows = [entry(observation(i, str(i).encode())) for i in range(1, 16)]
    current = observation(16, b"1")
    text = spatial_context("任务", {}, current, rows)
    assert "当前图像与 #1 完全相同，不足以证明机位相同" in text
    assert text.count("视角记录1。") == 1 and "视角记录2。" not in text
    assert "机位相对现在" not in text and "view_key" not in text


def test_missing_pose_does_not_inherit_other_rows_or_drop_errors():
    rows = [entry(observation(1, b"A", point())), entry(observation(2, b"B"))]
    rows.append({**history_entry(observation(3, b"C"), True, True), "error": "格式不对"})
    rows[1]["watch_note"] = "出现新物体"
    text = spatial_context("任务", {}, observation(4, b"B", point(x=-1)), rows)
    assert text.count("机位相对现在") == 1 and "相对任务起点，向后1米" in text
    assert "途中暂停线索（待核对）：出现新物体" in text and "#3｜未执行：格式不对" in text
    assert "当前图像与 #2 完全相同" in text
    assert "角差按0.1°显示）：#1。" in text
    assert "同向不代表同一位置或相同视野" in text
