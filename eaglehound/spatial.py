"""Describe public motion evidence and recall views without dead reckoning."""

import hashlib
import json
import math

from .core import Observation, Waypoint


def view_key(obs: Observation) -> bytes:
    # Exact recurrence only. Even identical images need not imply the same location.
    return hashlib.sha256(obs.rgb_png).digest()


def offset(x, y, z):
    parts = []
    for value, positive, negative in ((x, "前", "后"), (y, "左", "右"), (z, "上", "下")):
        if abs(value) > 1e-8:
            parts.append(f"向{positive if value > 0 else negative}{abs(value):.3g}米")
    return "、".join(parts) or "原地"


def heading(yaw):
    if abs(yaw) < 1e-8:
        return "朝向不变"
    return f"{'左' if yaw > 0 else '右'}转{abs(math.degrees(yaw)):.4g}°"


def describe_point(p):
    return f"{offset(p['x'], p['y'], p['z'])}，{heading(p['yaw'])}"


def motion_record(entry):
    request = " → ".join(describe_point(p) for p in entry["decision"]["waypoints"])
    result = entry["feedback"]
    status = {
        "completed": "完成",
        "rejected": "拒绝",
        "interrupted": "中断",
        "blocked": "遇阻",
        "reobserve": "提前停下重新观测",
    }[result["status"]]
    if result["reason"]:
        status += f"（{result['reason']}）"
    actual = result["actual"]
    if actual is None:
        evidence = "无实测数据，实际位移与转角未知"
    elif not actual:
        evidence = "未执行任何一段"
    else:
        evidence = "实测：" + " → ".join(describe_point(p) for p in actual)
    return f"请求：{request}。执行：{status}。{evidence}。"


def heading_difference(old: Waypoint, current: Waypoint):
    return round(math.degrees(math.remainder(old.yaw - current.yaw, math.tau)), 1)


def relative_view(old: Waypoint, current: Waypoint):
    """Express a historical body pose in the current body frame, never an object position."""
    dx, dy = old.x - current.x, old.y - current.y
    c, s = math.cos(current.yaw), math.sin(current.yaw)
    position = offset(c * dx + s * dy, c * dy - s * dx, old.z - current.z)
    yaw = heading_difference(old, current)
    direction = (
        "与现在同向" if yaw == 0 else f"朝向比现在偏{'左' if yaw > 0 else '右'}{abs(yaw):g}°"
    )
    return f"当时机位相对现在：{position}，{direction}"


def spatial_context(task, caps, obs, history):
    current = obs.state.odometry
    key = view_key(obs)
    match = next((row for row in reversed(history) if row["view_key"] == key), None)
    rows = history[-12:]
    if match is not None and match not in rows:
        rows = [match, *rows]
    lines = [
        f"任务：{task}",
        f"能力：{json.dumps(caps, ensure_ascii=False)}",
        "历史视角与当轮记录（每轮的请求和实测各点均相对该轮起点，不是逐段增量）：",
    ]
    same_heading = []
    for row in rows:
        parts = [f"#{row['frame_id']}"]
        if current is not None and row["odometry"] is not None:
            parts.append(relative_view(row["odometry"], current))
            if heading_difference(row["odometry"], current) == 0:
                same_heading.append(f"#{row['frame_id']}")
        if row.get("note"):
            parts.append("当时记录：" + row["note"])
        if "error" in row:
            parts.append("未执行：" + row["error"])
        else:
            parts.append(motion_record(row))
        if "watch_note" in row:
            parts.append("途中暂停线索（待核对）：" + row["watch_note"])
        lines.append("｜".join(parts))
    lines.append(f"当前 #{obs.frame_id}，状态 {obs.state.motion}。")
    if current is None:
        lines.append("位姿未知，无法据请求确定走过的路径或看过的方位。")
    else:
        lines.append("里程计：相对任务起点，" + describe_point(current.model_dump()) + "。")
        if rows:
            matches = "、".join(same_heading) or "无"
            lines.append(
                f"上述有测量的历史帧中，与当前机体同朝向的帧（角差按0.1°显示）：{matches}。"
                "同向不代表同一位置或相同视野。"
            )
    if match is not None:
        lines.append(f"当前图像与 #{match['frame_id']} 完全相同，不足以证明机位相同。")
    return "\n".join(lines)
