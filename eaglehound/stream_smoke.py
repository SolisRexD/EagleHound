"""CPU media replay against a loopback WS fixture or an explicitly supplied Basalt URL."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path

from PIL import Image
from websockets.asyncio.server import serve

from .agent_app.basalt_flow import OBSERVER_INSTRUCTIONS, BasaltFlowSession
from .agent_app.body import Observation
from .agent_app.inference import SessionError, TextDelta, TurnFinished
from .agent_app.vision import format_vision
from .basalt_navigation import validate_url

MOVES = ["L", "R", "U", "DN", "S"]
ACTION = {
    "type": "object",
    "properties": {
        "m": {"type": "string", "enum": MOVES},
        "j": {"type": "integer", "enum": [0, 1]},
        "a": {"type": "string", "enum": ["N", "ATTACK", "USE"]},
    },
    "required": ["m", "j", "a"],
    "additionalProperties": False,
}
MC_PROMPT = (
    "Choose one Minecraft navigation action from the visible stream. Return only JSON. "
    "m: L/R/U/DN/S (left/right/forward/back/still), j: jump 0/1, a: N/ATTACK/USE."
)


def prepare(kind: str, source: Path, count: int, fps: int, start: float) -> list[bytes]:
    if kind == "gui":
        files = [source] if source.is_file() else sorted(
            path for path in source.iterdir() if path.suffix.lower() in {".jpg", ".jpeg", ".png"}
        )
        if not files:
            raise ValueError("No screenshots found")
        frames = []
        for path in files[:count]:
            buffer = BytesIO()
            with Image.open(path) as image:
                image.convert("RGB").resize((1024, 576)).save(buffer, "JPEG", quality=90)
            frames.append(buffer.getvalue())
        return [frames[index % len(frames)] for index in range(count)]
    if not source.is_file():
        raise FileNotFoundError(source)
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-hwaccel", "none",
                "-ss", str(start), "-i", str(source.resolve()), "-an",
                "-vf", f"fps={fps},scale=1024:576", "-frames:v", str(count),
                "-c:v", "mjpeg", "-q:v", "3", str(Path(directory) / "%06d.jpg"),
            ],
            check=True,
        )
        frames = [path.read_bytes() for path in sorted(Path(directory).glob("*.jpg"))]
    if len(frames) != count:
        raise ValueError(f"Expected {count} frames, decoded {len(frames)} from {source.name}")
    return frames


def action_stats(outputs: list[dict]) -> dict:
    counts = Counter()
    for output in outputs:
        if (
            set(output) != set(ACTION["required"])
            or type(output["j"]) is not int
            or any(output[key] not in spec["enum"] for key, spec in ACTION["properties"].items())
        ):
            raise ValueError("Invalid MC action")
        counts[f"{output['m']}/{output['j']}/{output['a']}"] += 1
    top = max(counts.values(), default=0) / max(1, len(outputs))
    return {
        "actions": dict(counts),
        "unique_actions": len(counts),
        "dominant_share": top,
        "noncollapsed": len(outputs) >= 3 and len(counts) > 1 and top <= 0.95,
    }


def cadence(times: list[float], fps: int) -> dict:
    hz = (len(times) - 1) / (times[-1] - times[0])
    errors = sorted(abs((value - times[0]) - index / fps) for index, value in enumerate(times))
    p95 = errors[math.ceil(0.95 * len(errors)) - 1]
    return {
        "source_hz": hz,
        "p95_schedule_error_ms": 1000 * p95,
        "cadence_ok": abs(hz / fps - 1) <= 0.15 and p95 <= 1 / fps,
    }


async def fixture(socket, fusion: str) -> None:
    async def emit(kind, **fields):
        await socket.send(json.dumps({"type": kind, **fields}))

    start = json.loads(await socket.recv())
    if start["type"] != "start" or start["tools"]:
        raise ValueError("Expected a tool-free start")
    control = start["grammar"]["schema"] == ACTION
    route_b = fusion == "b"
    await emit("ready", root_len=128, capabilities=["vision_b236"] if route_b else [])
    seq, latched, turns, pts = 0, 0, 0, -1
    awaiting_step = False
    async for raw in socket:
        message = json.loads(raw)
        kind = message["type"]
        if kind == "end":
            return
        if kind == "vision_offer":
            if (message["fmt"], message["w"], message["h"]) != ("jpeg", 1024, 576):
                raise ValueError("Wrong replay dimensions or format")
            if not pts < message["pts_ms"] < math.inf:
                raise ValueError("Non-monotonic PTS")
            pts = message["pts_ms"]
            with Image.open(BytesIO(await socket.recv())) as image:
                if image.format != "JPEG" or image.size != (1024, 576):
                    raise ValueError("Header does not match image")
                image.verify()
            seq += 1
        elif (
            kind == "vision_latch" and message.get("exact") is True
            and seq > latched and not awaiting_step
        ):
            latched = seq
            awaiting_step = True
            extra = {}
            if route_b:
                extra = {
                    "history_rows": 16, "history_frames": int(seq > 1), "packet_bytes": 966656,
                    "compress_ms": 1.5, "pts_ms": pts,
                }
            await emit(
                "frame_ok", fusion=fusion, pos=128 + 300 * (turns + 1),
                vis_tokens=236 if route_b else 224, completed=seq, source_seq=seq,
                encode_ms=5, transport="pinned", xfer_ms=0.2, **extra,
            )
        elif kind == "step" and awaiting_step:
            awaiting_step = False
            output = (
                {"m": MOVES[turns % len(MOVES)], "j": 0, "a": "N"}
                if control else {"summary": f"fixture {latched}", "key_event": "", "changed": True}
            )
            turns += 1
            await emit("text_delta", text=json.dumps(output))
            await emit("turn_finished", metrics={"finish": "stop"})
        else:
            raise ValueError(f"Unexpected replay command {kind}")


@asynccontextmanager
async def endpoint(url: str | None, mock: str):
    if url:
        validate_url(url)
        yield url
    else:
        async with serve(
            lambda socket: fixture(socket, mock), "127.0.0.1", 0, compression=None
        ) as server:
            yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def replay(kind, frames, fps, log_path, *, mock="b", url=None, expect=None):
    control = kind == "mc"
    backend = "basalt" if url else "mock"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("x", encoding="utf-8") as log:
        def write(event, **fields):
            print(json.dumps({"type": event, **fields}, ensure_ascii=False), file=log, flush=True)

        write("start", source=kind, backend=backend, requested="b", frames=len(frames), fps=fps)
        async with endpoint(url, mock) as address:
            session = BasaltFlowSession(
                address, os.getenv("EAGLEHOUND_API_KEY", "") if url else "",
                system_prompt=MC_PROMPT if control else OBSERVER_INSTRUCTIONS,
                grammar=ACTION if control else None, reconnect=False, vision_mode="b",
                vision_exact=True, compact_every=0, token_watermark=0,
            )
            try:
                await session.start("Read visible subtitles." if kind == "subtitled" else "", ())
                fusion = session.vision.fusion
                write("ready", fusion=fusion, fallback=fusion == "a2")
                expected = expect or (mock if not url else None)
                if expected and fusion != expected:
                    raise ValueError(f"Expected {expected}, negotiated {fusion}")
                times = []
                origin = time.perf_counter()
                for index, jpeg in enumerate(frames):
                    await asyncio.sleep(max(0, origin + index / fps - time.perf_counter()))
                    times.append(time.perf_counter())
                    pts = index * 1000 / fps
                    await session.push_observation(
                        Observation(index + 1, image=jpeg, metadata={"pts_ms": pts})
                    )
                    await session.commit_observation()
                    write("frame", index=index + 1, pts_ms=pts, at_ms=(times[-1] - origin) * 1000)
                outputs = []
                metrics = {}
                chunks = []
                async with asyncio.timeout(30):
                    async for event in session.events():
                        if isinstance(event, SessionError):
                            raise ConnectionError(event.message)
                        if isinstance(event, TextDelta):
                            chunks.append(event.text)
                            continue
                        if not isinstance(event, TurnFinished) or event.reason != "stop":
                            raise ValueError(f"Incomplete or unexpected decision: {event}")
                        output = json.loads("".join(chunks))
                        chunks.clear()
                        if not isinstance(output, dict) or (not control and not output.get("summary")):
                            raise ValueError("Invalid replay output")
                        outputs.append(output)
                        metrics = event.vision
                        write("decision", turn=event.turn_id, output=output, **metrics)
                        if (
                            session.vision.last_pts == pts
                            and metrics["source_seq"] == session.vision.offers
                        ):
                            break
                if not metrics:
                    raise ConnectionError("No decision received")
                stats = action_stats(outputs) if control else {}
                summary = {
                    **cadence(times, fps), **stats, "backend": backend, "source": kind,
                    "decisions": len(outputs), "frames": len(frames),
                    "offers": session.vision.offers, **metrics,
                }
                summary["passed"] = (
                    summary["cadence_ok"] and len(outputs) >= 2
                    and stats.get("noncollapsed", True) and metrics["source_seq"] == len(frames)
                )
                write("summary", **summary)
            except Exception as error:
                write("error", message=f"{type(error).__name__}: {error}")
                raise
            finally:
                await session.close()
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    if rows[-1] != {"type": "summary", **summary} or len(rows) != 3 + len(frames) + len(outputs):
        raise OSError(f"Incomplete replay log: {log_path}")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for kind in ("mc", "gui", "subtitled"):
        parser.add_argument(f"--{kind}", type=Path)
    parser.add_argument("--frames", type=int, default=24)
    parser.add_argument("--fps", type=int, default=24)
    parser.add_argument("--start", type=float, default=0, help="Video seek offset in seconds")
    parser.add_argument("--out", type=Path, default=Path("runs") / f"smoke_{time.time_ns()}")
    server = parser.add_mutually_exclusive_group()
    server.add_argument("--url", help="Explicit Basalt WebSocket URL, sends supplied images")
    server.add_argument("--mock", choices=["b", "a2"], default="b")
    parser.add_argument("--expect", choices=["b", "a2"])
    args = parser.parse_args()
    sources = {kind: getattr(args, kind) for kind in ("mc", "gui", "subtitled")}
    if not any(sources.values()):
        parser.error("Supply --mc, --gui or --subtitled")
    if not (3 <= args.frames <= 80 and 1 <= args.fps <= 60 and 0 <= args.start < math.inf):
        parser.error("Require 3..80 frames, 1..60 fps and a finite nonnegative --start")
    success = True
    for kind, source in sources.items():
        if not source:
            continue
        path = args.out / f"{kind}.jsonl"
        frames = prepare(kind, source, args.frames, args.fps, args.start)
        result = asyncio.run(replay(
            kind, frames, args.fps, path, mock=args.mock, url=args.url, expect=args.expect
        ))
        status = "PASS" if result["passed"] else "FAIL"
        print(f"[{result['backend']} {status}] {path} {format_vision(result)}")
        success &= result["passed"]
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
