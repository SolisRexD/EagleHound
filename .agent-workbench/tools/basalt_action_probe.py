"""M0/M1a probe: real screen frame -> basalt OpenAI API -> ACTION JSON, latency at 5Hz.

No keystrokes are injected; this measures the inference loop only.
Run with: uv run python .agent-workbench/tools/basalt_action_probe.py
Requires the SSH tunnel 127.0.0.1:18093 -> container:8093 (basalt serve).
"""

from __future__ import annotations

import base64
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eaglehound.agent_app.game_body import WindowsScreenCapturer

URL = os.getenv("EAGLEHOUND_BASALT_URL", "http://127.0.0.1:18093")
MODEL = os.getenv("EAGLEHOUND_MODEL", "Qwen4-35B-A3B-NVFP4")
WINDOW = os.getenv("EAGLEHOUND_WINDOW_TITLE") or None
MAX_SIDE = int(os.getenv("EAGLEHOUND_MAX_SIDE", "768"))
FRAMES = int(os.getenv("EAGLEHOUND_FRAMES", "10"))
INTERVAL = float(os.getenv("EAGLEHOUND_INTERVAL", "0.2"))
SESSION = os.getenv("EAGLEHOUND_SESSION", f"probe-{int(time.time())}")

ACTION_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "action",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": ["press_key", "wait", "mouse_click"]},
                "key": {"type": "string"},
                "duration_ms": {"type": "integer"},
            },
            "required": ["name", "key", "duration_ms"],
            "additionalProperties": False,
        },
    },
}

SYSTEM = (
    "You are a real-time game agent. Each user message is the latest screen frame. "
    "Output exactly one action as JSON: name is press_key, wait or mouse_click; "
    "key is a keyboard key like left, right, up, down, z, x, c, space (empty for wait); "
    "duration_ms is how long to hold it. Act on what changed since the previous frame. "
    "If nothing needs a reaction, output wait."
)


def frame_message(png: bytes) -> dict:
    image = "data:image/png;base64," + base64.b64encode(png).decode()
    return {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": image}},
        {"type": "text", "text": "Latest frame. Next action?"},
    ]}


def one_request(client: httpx.Client, messages: list[dict]) -> dict:
    body = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": 96,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_effort": "off",
        "response_format": ACTION_SCHEMA,
        "session_id": SESSION,
    }
    started = time.monotonic()
    ttft = None
    text = ""
    usage = None
    with client.stream("POST", f"{URL}/v1/chat/completions", json=body, timeout=120) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                delta = choice.get("delta", {}).get("content")
                if delta:
                    if ttft is None:
                        ttft = time.monotonic() - started
                    text += delta
    total = time.monotonic() - started
    action = None
    try:
        action = json.loads(text)
    except json.JSONDecodeError:
        pass
    return {"ttft": ttft, "total": total, "text": text, "action": action, "usage": usage}


def main() -> None:
    capturer = WindowsScreenCapturer(WINDOW, max_side=MAX_SIDE)
    messages: list[dict] = [{"role": "system", "content": SYSTEM}]
    results = []
    with httpx.Client() as client:
        for index in range(FRAMES):
            loop_start = time.monotonic()
            png = capturer.capture()
            messages.append(frame_message(png))
            result = one_request(client, messages)
            results.append(result)
            usage = result["usage"] or {}
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
            print(
                f"[{index}] ttft={result['ttft'] and round(result['ttft'] * 1000)}ms "
                f"total={round(result['total'] * 1000)}ms "
                f"prompt_tokens={usage.get('prompt_tokens')} "
                f"cached={cached} "
                f"completion={usage.get('completion_tokens')} "
                f"action={result['action']}",
                flush=True,
            )
            if result["action"] is not None:
                messages.append({"role": "assistant", "content": result["text"]})
            else:
                messages.pop()
            sleep_left = INTERVAL - (time.monotonic() - loop_start)
            if sleep_left > 0:
                time.sleep(sleep_left)
    totals = [r["total"] for r in results[1:]] or [results[0]["total"]]
    ok = sum(1 for r in results if r["action"] is not None)
    print(
        f"summary: frames={len(results)} action_ok={ok}/{len(results)} "
        f"p50={round(statistics.median(totals) * 1000)}ms "
        f"p95={round(sorted(totals)[max(0, int(len(totals) * 0.95) - 1)] * 1000)}ms "
        f"rate={round(len(totals) / sum(totals), 2)}Hz (back-to-back)"
    )


if __name__ == "__main__":
    main()
