"""Public working notes and observation-time odometry, independent of the evaluator."""

import json
import math

from .core import Observation, Trajectory, Waypoint


def split_entry(text: str) -> tuple[str, str]:
    note, _, command = text.strip().partition("\n")
    note = note.strip()
    if not 0 < len(note) <= 300 or "{" in note or "}" in note:
        raise ValueError("请先写一行不含花括号的工作记录（最多 300 字），另起一行写一个动作 JSON。")
    return note, command.strip()


def pose(p: Waypoint | None) -> str:
    if p is None:
        return "位姿未知"
    return f"({p.x:.2f}, {p.y:.2f}, {p.z:.2f}) m，朝向 {math.degrees(p.yaw):+.1f}°"


def request_summary(action: Trajectory) -> str:
    return " → ".join(
        f"({p.x:g}, {p.y:g}, {p.z:g}) m / {math.degrees(p.yaw):+.1f}°" for p in action.waypoints
    )


def journal_context(task: str, caps: dict, obs: Observation, history: list[dict]) -> str:
    lines = [
        f"任务：{task}",
        f"能力：{json.dumps(caps, ensure_ascii=False)}",
        "工作日志（拍照时记录；位姿相对起点，航点请求相对当轮机体，角度左正右负）：",
    ]
    for entry in history[-12:]:
        line = f"#{entry['frame_id']} {entry['pose']}｜"
        if "error" in entry:
            if "note" in entry:
                line += entry["note"] + "｜"
            lines.append(line + "未执行：" + entry["error"])
        else:
            outcome = entry["feedback"]
            lines.append(
                line + f"{entry['note']}｜请求：{entry['request']}｜执行："
                f"{outcome['status']} {outcome['reason']}"
            )
            if "watch_note" in entry:
                lines.append("途中观察员请求暂停（线索待核对）：" + entry["watch_note"])
    if history and "feedback" in history[-1]:
        last = history[-1]
        action = {key: last[key] for key in ("decision", "feedback")}
        lines.append(
            "上轮请求与实际结果（相对上轮机体）：" + json.dumps(action, ensure_ascii=False)
        )
    lines.append(f"当前 #{obs.frame_id} {pose(obs.state.odometry)}，状态 {obs.state.motion}。")
    return "\n".join(lines)
