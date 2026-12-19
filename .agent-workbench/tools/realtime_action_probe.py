"""Closed-loop probe: real screen capture -> MiniCPM duplex -> ACTION -> Body execution.

Uses a recording input driver so no real keystrokes are injected.
Run with: uv run python .agent-workbench/tools/realtime_action_probe.py
Requires the SSH tunnel 127.0.0.1:18092 -> container:8092.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eaglehound.agent_app.game_body import (  # noqa: E402
    DEFAULT_DESKTOP_KEYS,
    GameBody,
    WindowsScreenCapturer,
)
from eaglehound.agent_app.runtime import Agent  # noqa: E402
from eaglehound.agent_app.websocket import WebSocketInferenceSession  # noqa: E402

URL = os.getenv("EAGLEHOUND_WS_URL", "ws://127.0.0.1:18092/v1/realtime?duplex=1&model=minicpm-o-4_5")
MODEL = os.getenv("EAGLEHOUND_MODEL", "minicpm-o-4_5")
WINDOW = os.getenv("EAGLEHOUND_WINDOW_TITLE") or None


class RecordingDriver:
    def __init__(self):
        self.calls: list[str] = []

    def key_down(self, key):
        self.calls.append(f"down:{key}")

    def key_up(self, key):
        self.calls.append(f"up:{key}")

    def mouse_move(self, x, y):
        self.calls.append(f"move:{x},{y}")

    def mouse_click(self, button="left"):
        self.calls.append(f"click:{button}")

    def release_all(self):
        self.calls.append("release_all")


async def main() -> None:
    driver = RecordingDriver()
    body = GameBody(
        WindowsScreenCapturer(WINDOW, max_side=int(os.getenv("EAGLEHOUND_MAX_SIDE", "768"))),
        driver,
        keymap=DEFAULT_DESKTOP_KEYS,
        name=WINDOW or "desktop",
    )
    events: list[str] = []
    timings: dict[str, float] = {}

    def on_event(event):
        line = f"{event.kind}: {event.message}"
        events.append(line)
        timings.setdefault(event.kind, time.monotonic())
        print(line, flush=True)

    session = WebSocketInferenceSession(URL, MODEL, connect_timeout=30, max_output_tokens=128)
    agent = Agent(session, body, on_event=on_event)
    await agent.start(
        "Observe the screen. Move right briefly using press_key with key 'right' "
        "and duration 0.3, then report what you see."
    )
    started = time.monotonic()
    try:
        for _ in range(4):
            await agent.observe()
            await session.commit_observation()
            await asyncio.sleep(6)
            if any(line.startswith("tool_finished") for line in events):
                break
        await asyncio.sleep(2)
    finally:
        await agent.close()
    print("DRIVER CALLS:", driver.calls)
    acted = any(line.startswith("tool_started") for line in events)
    print("ACTION EXECUTED:", acted)
    if "tool_finished" in timings:
        print(f"LATENCY observe->action done: {timings['tool_finished'] - started:.2f}s")
    if "text" in timings:
        print(f"LATENCY observe->first text: {timings['text'] - started:.2f}s")


if __name__ == "__main__":
    asyncio.run(main())
