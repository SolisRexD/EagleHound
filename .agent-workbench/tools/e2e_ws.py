"""Phase 3 E2E: real screen stream over the WS gateway, 220 frames, compacts, a human interjection.

    uv run python .agent-workbench/tools/e2e_ws.py [--url ws://127.0.0.1:18093/v1/stream/session] [--frames 220]
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import math
import statistics
import time
from pathlib import Path

import websockets

SYSTEM = ("You are a real-time visual observer watching a computer screen. Each frame is the latest screen image. "
          "Output JSON only: summary (one short sentence describing what is on screen and what changed) and "
          "changed (true if anything moved since the previous frame). Be concise and factual. "
          "Watch for window changes, cursor motion, scrolling text, dialogs appearing and disappearing, and any "
          "animation or video playing on screen. Describe only what is visible, never guess hidden content. "
          "Keep every summary under twenty words. When nothing changed, say so plainly and set changed to false. "
          "You are part of a continuous streaming loop: many frames per second, so brevity matters more than detail.")
GRAMMAR = {"kind": "json_schema", "schema": {"type": "object", "properties": {
    "summary": {"type": "string"}, "changed": {"type": "boolean"}},
    "required": ["summary", "changed"], "additionalProperties": False}}
CLOSE = "\n<|im_end|>\n<|im_start|>assistant\n"
W, H = 480, 270


def capture_rgb() -> bytes:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    hdc = user32.GetDC(0)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, W, H)
    gdi32.SelectObject(mem, bmp)
    gdi32.SetStretchBltMode(mem, 4)
    gdi32.StretchBlt(mem, 0, 0, W, H, hdc, 0, 0, sw, sh, 0x00CC0020)

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("flags", ctypes.c_uint),
                    ("hCursor", ctypes.c_void_p), ("pt", POINT)]

    class BMIH(ctypes.Structure):
        _fields_ = [("biSize", ctypes.c_uint), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                    ("biPlanes", ctypes.c_ushort), ("biBitCount", ctypes.c_ushort), ("biCompression", ctypes.c_uint),
                    ("biSizeImage", ctypes.c_uint), ("biXPelsPerMeter", ctypes.c_long),
                    ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", ctypes.c_uint), ("biClrImportant", ctypes.c_uint)]

    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if user32.GetCursorInfo(ctypes.byref(ci)) and ci.flags & 1:
        user32.DrawIconEx(mem, int(ci.pt.x * W / sw), int(ci.pt.y * H / sh), ci.hCursor, 0, 0, 0, None, 3)
    bmi = BMIH()
    bmi.biSize = ctypes.sizeof(BMIH)
    bmi.biWidth, bmi.biHeight = W, -H
    bmi.biPlanes, bmi.biBitCount, bmi.biCompression = 1, 32, 0
    buf = ctypes.create_string_buffer(W * H * 4)
    gdi32.GetDIBits(mem, bmp, 0, H, buf, ctypes.byref(bmi), 0)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(0, hdc)
    bgra = buf.raw
    rgb = bytearray(W * H * 3)
    for i in range(W * H):
        rgb[i * 3] = bgra[i * 4 + 2]
        rgb[i * 3 + 1] = bgra[i * 4 + 1]
        rgb[i * 3 + 2] = bgra[i * 4]
    return bytes(rgb)


def move_cursor(i: int) -> None:
    angle = 2 * math.pi * i / 60
    ctypes.windll.user32.SetCursorPos(int(700 + 200 * math.cos(angle)), int(450 + 180 * math.sin(angle)))


async def recv_json(ws):
    while True:
        raw = await ws.recv()
        if isinstance(raw, bytes):
            continue
        return json.loads(raw)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://127.0.0.1:18093/v1/stream/session")
    ap.add_argument("--frames", type=int, default=220)
    ap.add_argument("--out", default="E:/Basalt2Flow/bench/results/e2e_phase3.json")
    ap.add_argument("--synthetic", action="store_true")
    a = ap.parse_args()
    records, samples = [], []
    interrupt = None
    async with websockets.connect(a.url, max_size=32 * 1024 * 1024) as ws:
        await ws.send(json.dumps({"type": "start", "system": SYSTEM, "grammar": GRAMMAR, "effort": "off"}))
        ready = await recv_json(ws)
        assert ready["type"] == "ready", ready
        print("ready root_len", ready["root_len"], flush=True)
        for i in range(1, a.frames + 1):
            if i % 80 == 0:
                await ws.send(json.dumps({"type": "compact", "summary": "Recent frames: desktop with moving cursor; no abrupt changes."}))
                m = await recv_json(ws)
                assert m["type"] == "compact_ok", m
                print(f"compact at {i}: pos {m['pos']}", flush=True)
            move_cursor(i)
            rgb = await asyncio.to_thread(capture_rgb)
            await ws.send(json.dumps({"type": "frame", "fmt": "rgb", "w": W, "h": H, "text": CLOSE, "bytes": len(rgb)}))
            await ws.send(rgb)
            ok = await recv_json(ws)
            assert ok["type"] == "frame_ok", ok
            t0 = time.monotonic()
            await ws.send(json.dumps({"type": "step", "max_new": 64}))
            text = ""
            metrics = None
            while True:
                m = await recv_json(ws)
                if m["type"] == "text_delta":
                    text += m["text"]
                elif m["type"] == "turn_finished":
                    metrics = m["metrics"]
                    break
                elif m["type"] == "error":
                    raise RuntimeError(m["message"])
            e2e = (time.monotonic() - t0) * 1000
            records.append({"frame": i, "e2e_ms": e2e, "encode_ms": ok["encode_ms"], **metrics})
            if i <= 3 or i > a.frames - 3:
                samples.append({"frame": i, "text": text})
            if i == 120:
                await ws.send(json.dumps({"type": "user", "text": "Count from 1 to 300 separated by commas. Output only the numbers, nothing else."}))
                await recv_json(ws)
                await ws.send(json.dumps({"type": "step", "max_new": 512, "effort": "low"}))
                t_int = time.monotonic()
                await ws.send(json.dumps({"type": "interrupt"}))
                while True:
                    m = await recv_json(ws)
                    if m["type"] == "turn_finished":
                        interrupt = {"latency_ms": (time.monotonic() - t_int) * 1000, "finish": m["metrics"]["finish"]}
                        break
                await ws.send(json.dumps({"type": "user", "text": "Now answer briefly: what is moving on the screen right now? One sentence."}))
                await recv_json(ws)
                await ws.send(json.dumps({"type": "step", "max_new": 96, "effort": "low"}))
                answer = ""
                while True:
                    m = await recv_json(ws)
                    if m["type"] == "text_delta":
                        answer += m["text"]
                    elif m["type"] == "turn_finished":
                        break
                interrupt["answer"] = answer
                print("interjection answer:", answer, flush=True)
            if i % 40 == 0:
                print(f"{i}/{a.frames} e2e {e2e:.0f}ms", flush=True)
        await ws.send(json.dumps({"type": "end"}))
    e2e = [r["e2e_ms"] for r in records[3:]]
    pct = lambda v, p: sorted(v)[min(len(v) - 1, max(0, math.ceil(len(v) * p) - 1))]
    report = {"frames": a.frames, "ready_root_len": ready["root_len"],
              "e2e_ms": {"p50": round(pct(e2e, .5), 1), "p95": round(pct(e2e, .95), 1), "p99": round(pct(e2e, .99), 1)},
              "encode_ms_p50": round(pct([r["encode_ms"] for r in records[3:]], .5), 1),
              "pp_ms_p50": round(pct([r["pp_ms"] for r in records[3:]], .5), 1),
              "interrupt": interrupt, "samples": samples, "records": records}
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"E2E p50={report['e2e_ms']['p50']}ms p95={report['e2e_ms']['p95']}ms interrupt={interrupt['latency_ms']:.1f}ms")
    print("report:", out)


if __name__ == "__main__":
    asyncio.run(main())