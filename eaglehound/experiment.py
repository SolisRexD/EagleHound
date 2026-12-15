"""Private measurements, outcome scoring and per-run evidence."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Protocol

from pydantic import Field

from .core import Record, Waypoint


class Task(Record):
    task: str = Field(min_length=1)
    target: str = Field(min_length=1)
    max_distance_m: float = Field(gt=0)
    min_visible_fraction: float = Field(gt=0, le=1)


@dataclass(frozen=True)
class Measurement:
    distance_m: float
    visible_fraction: float


class Inspector(Protocol):
    def measure(self, frame_id: int, target: str) -> Measurement: ...
    def overview(self) -> bytes: ...
    def trajectory(self) -> list[Waypoint] | None: ...


def score(task: Task | None, termination: str, evidence: Measurement | None) -> bool | None:
    if task is None:
        return None
    return (
        termination == "found"
        and evidence is not None
        and evidence.distance_m <= task.max_distance_m
        and evidence.visible_fraction >= task.min_visible_fraction
    )


def dump(path: Path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8"
    )


class Experiment:
    def __init__(self, root: Path, inspector: Inspector, task: Task | None):
        self.path = root / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        self.private = self.path / "private"
        self.private.mkdir(parents=True)
        self.inspector = inspector
        self.task = task
        self.last = None
        self.first = None
        self.events = []
        if task:
            dump(self.private / "task.json", task.model_dump())

    def observe(self, frame_id: int, png: bytes):
        (self.path / f"{frame_id}.png").write_bytes(png)
        (self.private / f"{frame_id}.png").write_bytes(self.inspector.overview())
        if self.task:
            self.last = self.inspector.measure(frame_id, self.task.target)
            self.first = self.first or self.last
            dump(self.private / f"{frame_id}.json", asdict(self.last))

    def record(self, event: dict):
        self.events.append(event)
        with (self.path / "steps.jsonl").open("a", encoding="utf8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")

    def finish(self, termination: str, elapsed: float) -> dict:
        success = score(self.task, termination, self.last)
        track = self.inspector.trajectory()
        moved = None
        if track is not None:
            dump(self.private / "trajectory.json", [p.model_dump() for p in track])
            moved = any(abs(p.x) + abs(p.y) + abs(p.z) > 1e-6 for p in track)
        result = {
            "termination": termination,
            "success": success,
            "turns": len(self.events),
            "elapsed_s": round(elapsed, 3),
            "initially_hidden": self.first.visible_fraction == 0 if self.first else None,
            "translated": moved,
        }
        dump(self.path / "result.json", result)
        self._report(result)
        return result

    def _report(self, result):
        meta = json.loads((self.path / "run.json").read_text(encoding="utf8"))
        label = {True: "通过", False: "未通过", None: "未标注"}[result["success"]]
        mode = "脚本回放" if meta.get("mode") == "scripted" else "模型接口"
        html = [
            """<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EagleHound · 实验回放</title><style>
body{margin:4% auto;padding:0 4%;max-width:1060px;background:#11202a;color:#eff6fa;
font:16px/1.6 system-ui,sans-serif}b,summary{color:#64e3d5}h1{font-size:clamp(21px,3vw,30px)}
section{border-top:1px solid #395161;margin:28px 0;padding:18px 0}
div{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:16px}
figure{margin:0;color:#aac2cd}img{display:block;width:100%;margin:8px 0;border-radius:6px}
pre{white-space:pre-wrap;overflow-wrap:anywhere}summary{cursor:pointer}
</style><body><b>EAGLEHOUND &nbsp; / &nbsp; 实验回放</b>""",
            f"<h1>{escape(meta['task'])}</h1>",
            (
                f"{mode} · {escape(meta['requested_model'])} · {label} · {result['termination']} · "
                f"{len(self.events)} 轮 · {result['elapsed_s']} s"
            ),
            f"<details><summary>系统提示词</summary><pre>{escape(meta['instructions'])}</pre></details>",
        ]
        for event in self.events:
            i = event["frame_id"]
            html.append(f"""<section><b>#{i:02}</b><div>
<figure>模型输入 · RGB<img src="{i}.png" alt="第一人称观测"></figure>
<figure>仅评估端 · 轨迹<img src="private/{i}.png" alt="场景俯视"></figure></div>""")
            if self.task:
                truth = json.loads((self.private / f"{i}.json").read_text(encoding="utf8"))
                html.append(
                    f"仅评估端 · 距离 {truth['distance_m']:.2f} m"
                    f" · 目标占画面 {truth['visible_fraction']:.2%}"
                )
            if event.get("error_kind") == "timeout":
                html.append(
                    f"<b>请求超时</b> · 本轮等待 {event['inference_s']} s，"
                    f"发起时整局剩余 {event['request_budget_s']} s。未取得完整回复，未执行动作。"
                )
            if "text" in event:
                html.append(f"<pre>{escape(event['text'])}</pre>")
            if "error" in event:
                html.append(f"<pre>{escape(event['error'])}</pre>")
            if "feedback" in event:
                html.append(f"<b>{escape(event['feedback']['status'])}</b>")
            details = json.dumps(event, ensure_ascii=False, indent=2)
            html.append(
                f"<details><summary>上下文与执行记录</summary><pre>{escape(details)}</pre></details></section>"
            )
        (self.path / "index.html").write_text("\n".join(html) + "</body></html>", encoding="utf8")
