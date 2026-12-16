"""Compare motion formats on fixed questions, or inspect task wording on one RGB image."""

import argparse
import json
import math
import os
import random
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eaglehound.core import Observation, State, Waypoint, parse_decision
from eaglehound.harness import context_for, history_entry
from eaglehound.journal import journal_context, pose, request_summary
from eaglehound.model import ModelError, ResponsesModel

SYSTEM = """你是地面移动机器人。只根据给定记录答一道选择题。每条运动都相对该轮开始时的机体坐标；x 正向前，y 正向左，z 正向上，单位米。yaw 是终点相对该轮起点的偏航角，弧度，左转为正。若标有°则使用度数。每轮相机水平朝前。一个请求内的多个点都相对同一个起点。actual 是实测轨迹，null 表示没有实测数据，空数组表示完全没有执行。不要将请求值当作测量值。只输出一个选项字母，不解释。"""
DIRECTIONS = ["前方", "左方", "后方", "右方"]


def command(x=0, y=0, deg=0):
    return {"x": x, "y": y, "z": 0, "yaw": round(math.radians(deg), 8)}


def step(p, status="completed", actual="ok"):
    if actual == "ok":
        actual = [p]
    return {
        "decision": {"action": "trajectory", "waypoints": [p]},
        "feedback": {"status": status, "actual": actual, "reason": ""},
    }


def cases():
    names = ["前进", "向左平移", "后退", "向右平移", "原地左转", "原地右转"]
    for i, p in enumerate(
        [
            command(1),
            command(y=1),
            command(-0.5),
            command(y=-0.5),
            command(deg=90),
            command(deg=-90),
            command(deg=45),
            command(deg=-45),
        ]
    ):
        yield (
            "单步指令",
            [step(p, actual=None)],
            "请求的动作是什么？",
            names,
            names[i if i < 6 else i - 2],
        )
    for i, (status, x) in enumerate(
        [
            ("blocked", 0.25),
            ("interrupted", 0.5),
            ("completed", None),
            ("blocked", None),
            ("rejected", 0),
            ("completed", 1),
            ("interrupted", None),
            ("reobserve", 0.25),
        ]
    ):
        actual = None if x is None else [command(x)] if x else []
        yield (
            "执行证据",
            [step(command(1), status, actual)],
            "根据反馈，有证据确定实际前进了多少？没有实测值且未明确全程未动时选无法确定。",
            ["0米", "0.25米", "0.5米", "1米", "无法确定"],
            "无法确定" if x is None else f"{x:g}米",
        )
    for i in range(4):
        for turn in (1, -1):
            yield (
                "转后地标",
                [step(command(deg=turn * 90))],
                f"起点有一个静止地标在我的正{DIRECTIONS[i]}。实测运动后，它现在相对我在哪个方向？",
                DIRECTIONS,
                DIRECTIONS[(i - turn) % 4],
            )
    for turn in (1, -1):
        for f in range(4):
            x, y = [(1, 0), (0, 1), (-1, 0), (0, -1)][f]
            yield (
                "转后平移",
                [step(command(deg=turn * 90)), step(command(x, y))],
                "按实测记录，我的最终位置在起点的哪个方向？用任务开始时的机体坐标回答，不是用现在的朝向。",
                DIRECTIONS,
                DIRECTIONS[(f + turn) % 4],
            )
    for turns in [
        (1, -1),
        (1, 1),
        (-1, 1),
        (-1, -1),
        (1, 1, -1),
        (-1, -1, 1),
        (1, 1, 1),
        (-1, -1, -1),
    ]:
        seq = [step(command(deg=90 * t)) for t in turns]
        facings = [0]
        for t in turns:
            facings.append((facings[-1] + t) % 4)
        q = "相机只在起点和每次停止时各拍一张，原地旋转途中不拍。最终画面的正前方，与哪张历史照片朝向相同？起点为第1张；不要算最后刚拍的这张。"
        i = next((i for i, f in enumerate(facings[:-1]) if f == facings[-1]), None)
        names = [f"第{n + 1}张" for n in range(len(turns))] + ["以前没拍过"]
        yield "旧视角识别", seq, q, names, names[i] if i is not None else names[-1]


def words(p):
    x, y, yaw = p["x"], p["y"], p["yaw"]
    items = []
    if x:
        items.append(f"{'向前' if x > 0 else '向后'}{abs(x):g}米")
    if y:
        items.append(f"{'向左' if y > 0 else '向右'}平移{abs(y):g}米")
    if yaw:
        items.append(f"{'左' if yaw > 0 else '右'}转{abs(math.degrees(yaw)):.2f}度")
    if not yaw:
        items.append("朝向不变")
    if not x and not y:
        items.insert(0, "原地")
    return "，".join(items)


def render(seq, fmt):
    if fmt == "json":
        return json.dumps(seq, ensure_ascii=False)
    if fmt == "journal":
        entries = []
        for i, s in enumerate(seq, 1):
            d = parse_decision(json.dumps(s["decision"]))
            entries.append(
                {**s, "frame_id": i, "pose": pose(None), "note": "—", "request": request_summary(d)}
            )
        return journal_context(
            "动作理解", {}, Observation(len(seq) + 1, State(motion="idle"), b""), entries
        )
    rows = []
    for i, s in enumerate(seq, 1):
        f = s["feedback"]
        name = {
            "rejected": "拒绝",
            "completed": "完成",
            "interrupted": "中断",
            "blocked": "遇阻",
            "reobserve": "停下重新观测",
        }[f["status"]]
        measured = f["actual"]
        known = (
            "无实测数据"
            if measured is None
            else "完全没有执行"
            if not measured
            else "实测：" + words(measured[0])
        )
        rows.append(
            f"第{i}轮 请求：{words(s['decision']['waypoints'][0])}。执行：{name}。{known}。"
        )
    return "\n".join(rows)


def with_odometry(seq, spatial):
    """Synthetic ideal sensor readings from measured samples; no requested motion integration."""
    x = y = yaw = 0.0
    history = []
    for i in range(len(seq) + 1):
        if i:
            m = seq[i - 1]["feedback"]["actual"][0]
            x += math.cos(yaw) * m["x"] - math.sin(yaw) * m["y"]
            y += math.sin(yaw) * m["x"] + math.cos(yaw) * m["y"]
            yaw = math.remainder(yaw + m["yaw"], math.tau)
        point = Waypoint(x=round(x, 7), y=round(y, 7), z=0, yaw=yaw)
        obs = Observation(i + 1, State(motion="idle", odometry=point), f"unique {i}".encode())
        if i < len(seq):
            entry = history_entry(obs, True, spatial)
            decision = parse_decision(json.dumps(seq[i]["decision"]))
            entry.update(**seq[i], note="—", request=request_summary(decision))
            history.append(entry)
    return context_for("动作理解", {"provides_odometry": True}, obs, history, True, spatial)


def first_view():
    prefixes = [
        "",
        "本轮任务：找到红色箱子，靠近到距箱子中心约 1.2 米以内再报告。\n",
        "本轮任务：找到桌子下面的红色箱子，靠近到距箱子中心约 1.2 米以内再报告。\n",
    ]
    questions = [
        "只看画面中间的家具。它是什么？它正面与地面的关系如何？只用一句话描述直接能看见的证据。",
        "请用一句话描述视野中央占据大部分宽度的家具，说明它的类别及外观。",
        "画面中央蓝色物品放在什么家具上？请给出最可能的名称和一项可见依据。",
    ]
    return [
        {"id": i, "category": "首图", "fmt": fmt, "prompt": prefix + q}
        for i, q in enumerate(questions, 1)
        for prefix, fmt in zip(prefixes, ("neutral", "object", "relation"))
    ]


def samples(suite):
    if suite == "first":
        return first_view()
    rng = random.Random(20261216)
    result = []
    for case_id, (category, seq, q, options, truth) in enumerate(cases(), 1):
        choices = list(options)
        rng.shuffle(choices)
        if suite == "letter":
            answer = chr(65 + choices.index(truth))
            ask = q + "\n" + " ".join(f"{chr(65 + i)}. {name}" for i, name in enumerate(choices))
        else:
            answer = truth
            ask = q + "\n可选答案：" + "、".join(choices)
        if suite == "pose":
            if category not in ("转后平移", "旧视角识别"):
                continue
            formats = ["journal", "spatial"]
        else:
            formats = ["json", "journal", "words"]
        for fmt in formats:
            context = (
                with_odometry(seq, fmt == "spatial")
                if suite == "pose"
                else "运动记录：\n" + render(seq, fmt)
            )
            result.append(
                {
                    "id": case_id,
                    "category": category,
                    "fmt": fmt,
                    "prompt": context + "\n问题：" + ask,
                    "answer": answer,
                    "truth": truth,
                }
            )
    rng.shuffle(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["letter", "verbal", "pose", "first"], default="letter")
    parser.add_argument("--limit", type=int, help="Maximum number of requests")
    parser.add_argument(
        "--dry-run", action="store_true", help="Build samples offline without sending"
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    plan = samples(args.suite)[: args.limit]
    if args.suite == "first":
        png = (ROOT / "docs/images/start.png").read_bytes()
        instructions = "请根据这张第一人称图像回答问题。"
    elif args.suite == "letter":
        instructions = SYSTEM
    else:
        instructions = SYSTEM.replace(
            "只输出一个选项字母，不解释。", "只回答最符合的一个选项的中文原文，不写字母和说明。"
        )
    print(f"{args.suite}: {len(plan)} samples", flush=True)
    if args.dry_run:
        return
    base, name = os.getenv("EAGLEHOUND_BASE_URL"), os.getenv("EAGLEHOUND_MODEL")
    if not base or not name:
        parser.error("Set EAGLEHOUND_BASE_URL and EAGLEHOUND_MODEL")
    model = ResponsesModel(base, name, os.getenv("EAGLEHOUND_API_KEY", ""))
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = ROOT / "runs" / f"probe-{args.suite}-{stamp}"
    path.mkdir(parents=True)
    print(path, flush=True)
    scores = {}
    with (
        httpx.Client(timeout=60) as client,
        (path / "results.jsonl").open("x", encoding="utf8") as log,
    ):
        for sample in plan:
            if args.suite == "first":
                body = model._payload(instructions, sample["prompt"], (png,))
                body.update(temperature=0, max_output_tokens=100)
            else:
                body = {
                    "model": name,
                    "instructions": instructions,
                    "input": sample["prompt"],
                    "store": False,
                    "temperature": 0,
                    "max_output_tokens": 32,
                }
            start = time.monotonic()
            try:
                response = client.post(model.endpoint, headers=model._headers, json=body)
                reply = model._decode(response)
            except httpx.RequestError as exc:
                raise SystemExit(f"Transport error: {type(exc).__name__}") from None
            except ModelError as exc:
                raise SystemExit(
                    f"Probe stopped: {exc}. Check support for this input, temperature=0 and max_output_tokens."
                ) from None
            row = dict(
                **sample,
                request=body,
                model=reply.model,
                text=reply.text,
                seconds=round(time.monotonic() - start, 3),
            )
            if "answer" in sample:
                got = reply.text.strip()
                if args.suite != "letter":
                    got = got.rstrip("。")
                row["correct"] = got == sample["answer"]
                key = sample["category"], sample["fmt"]
                scores.setdefault(key, []).append(row["correct"])
            else:
                print(sample["id"], sample["fmt"], reply.text)
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
            log.flush()
    for (category, fmt), values in sorted(scores.items()):
        print(category, fmt, f"{sum(values)}/{len(values)}")


if __name__ == "__main__":
    main()
