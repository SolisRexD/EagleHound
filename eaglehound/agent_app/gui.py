"""Lightweight three-column desktop demo for the Agent runtime."""

from __future__ import annotations

import base64
import os
import tkinter as tk
from tkinter import ttk

from .adapters import FakeInferenceSession
from .basalt_flow import BasaltFlowSession
from .body import FakeBody
from .game_body import (
    DEFAULT_DESKTOP_KEYS,
    GameBody,
    KeyMap,
    WindowsInputDriver,
    WindowsScreenCapturer,
    _encode_png,
)
from .http import HTTPInferenceSession
from .observer import ObserverBody, VideoCapturer
from .runtime import Agent, AgentController, AgentEvent
from .websocket import WebSocketInferenceSession


class AgentApp:
    def __init__(
        self,
        root: tk.Tk,
        session=None,
        body=None,
        *,
        poll_interval_ms: int = 1000,
        commit_on_observation: bool = False,
    ):
        self.root = root
        self.root.title("EagleHound Agent")
        self.root.geometry("1280x760")
        self._image = None
        self._poll_interval_ms = max(50, int(poll_interval_ms))
        self._build_layout()
        self._controller = AgentController(
            Agent(
                session or FakeInferenceSession(),
                body or FakeBody(),
                on_event=self._on_agent_event,
                commit_on_observation=commit_on_observation,
            )
        )
        self._controller.start("在当前身体中观察并执行用户要求")
        self.root.after(self._poll_interval_ms, self._poll_observation)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _build_layout(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.columnconfigure(1, weight=1)
        self.root.columnconfigure(2, weight=2)
        self.root.rowconfigure(0, weight=1)

        chat = ttk.LabelFrame(self.root, text="聊天 / 插话", padding=8)
        state = ttk.LabelFrame(self.root, text="Agent 状态与事件", padding=8)
        view = ttk.LabelFrame(self.root, text="身体视角", padding=8)
        chat.grid(row=0, column=0, sticky="nsew", padx=(8, 4), pady=8)
        state.grid(row=0, column=1, sticky="nsew", padx=4, pady=8)
        view.grid(row=0, column=2, sticky="nsew", padx=(4, 8), pady=8)
        chat.rowconfigure(0, weight=1)
        chat.columnconfigure(0, weight=1)
        state.rowconfigure(0, weight=1)
        state.columnconfigure(0, weight=1)
        view.rowconfigure(0, weight=1)
        view.columnconfigure(0, weight=1)

        self.chat = tk.Text(chat, wrap="word", state="disabled", height=20)
        self.chat.grid(row=0, column=0, columnspan=2, sticky="nsew")
        self.input = ttk.Entry(chat)
        self.input.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.input.bind("<Return>", lambda _event: self._send())
        ttk.Button(chat, text="发送", command=self._send).grid(row=1, column=1, padx=(6, 0), pady=(8, 0))
        ttk.Button(chat, text="取消当前动作", command=self._cancel).grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0)
        )

        self.events = tk.Listbox(state)
        self.events.grid(row=0, column=0, sticky="nsew")

        self.canvas = tk.Canvas(view, background="#111827", highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.view_status = ttk.Label(view, text="等待身体观察")
        self.view_status.grid(row=1, column=0, sticky="w", pady=(8, 0))

    def _send(self) -> None:
        message = self.input.get().strip()
        if message:
            self.input.delete(0, tk.END)
            self._controller.send_user_message(message)

    def _cancel(self) -> None:
        self._controller.cancel_current_action()

    def _poll_observation(self) -> None:
        self._controller.observe()
        self.root.after(self._poll_interval_ms, self._poll_observation)

    def _on_agent_event(self, event: AgentEvent) -> None:
        self.root.after(0, lambda: self._render_event(event))

    def _render_event(self, event: AgentEvent) -> None:
        if event.kind in {"text", "user", "tool_finished", "error", "cancelled"}:
            self.chat.configure(state="normal")
            prefix = "Agent" if event.kind == "text" else event.kind
            self.chat.insert(tk.END, f"{prefix}: {event.message}\n")
            self.chat.see(tk.END)
            self.chat.configure(state="disabled")
        self.events.insert(tk.END, f"{event.kind}: {event.message}")
        self.events.see(tk.END)
        observation = event.data.get("observation")
        if observation is not None:
            self.view_status.configure(text=observation.description or f"frame {observation.frame_id}")
            image = observation.image
            if image is None and observation.rgb and observation.width and observation.height:
                image = _rgb_to_png(observation.rgb, observation.width, observation.height)
            self._render_image(image)

    def _render_image(self, image: bytes | None) -> None:
        self.canvas.delete("all")
        if image:
            try:
                encoded = base64.b64encode(image).decode("ascii")
                self._image = tk.PhotoImage(data=encoded)
                self.canvas.create_image(20, 20, image=self._image, anchor="nw")
                return
            except tk.TclError:
                pass
        self.canvas.create_text(20, 20, anchor="nw", fill="white", text="无可显示图像")

    def close(self) -> None:
        self._controller.close()
        self.root.destroy()


def run_gui(
    base_url: str | None = None,
    model: str | None = None,
    api_key: str = "",
    *,
    stream: bool = False,
    endpoint: str = "/responses",
    ws_url: str | None = None,
    basalt_url: str | None = None,
    video_path: str | None = None,
    compact_every: int | None = None,
    window_title: str | None = None,
    keymap_path: str | None = None,
    poll_interval_ms: int | None = None,
) -> int:
    root = tk.Tk()
    session = None
    body = None
    commit_on_observation = False
    if basalt_url:
        session = BasaltFlowSession(
            basalt_url,
            api_key,
            **({"compact_every": compact_every} if compact_every else {}),
        )
        capturer = VideoCapturer(video_path) if video_path else WindowsScreenCapturer(window_title)
        body = ObserverBody(capturer)
        commit_on_observation = True
        if poll_interval_ms is None:
            poll_interval_ms = 200
    elif ws_url and model:
        session = WebSocketInferenceSession(ws_url, model, api_key)
        if poll_interval_ms is None:
            poll_interval_ms = 200
    elif base_url and model:
        session = HTTPInferenceSession(base_url, model, api_key, stream=stream, endpoint=endpoint)
    if session is not None and body is None and os.name == "nt":
        keymap = KeyMap.from_json(keymap_path) if keymap_path else KeyMap(dict(DEFAULT_DESKTOP_KEYS))
        body = GameBody(
            WindowsScreenCapturer(window_title),
            WindowsInputDriver(),
            keymap=keymap,
            name=window_title or "desktop",
        )
    AgentApp(
        root,
        session=session,
        body=body,
        poll_interval_ms=poll_interval_ms or 1000,
        commit_on_observation=commit_on_observation,
    )
    root.mainloop()
    return 0


def _rgb_to_png(rgb: bytes, width: int, height: int) -> bytes:
    bgra = bytearray(width * height * 4)
    bgra[0::4] = rgb[2::3]
    bgra[1::4] = rgb[1::3]
    bgra[2::4] = rgb[0::3]
    bgra[3::4] = b"\xff" * (width * height)
    return _encode_png(width, height, bytes(bgra))


def main() -> None:
    run_gui(
        os.getenv("EAGLEHOUND_BASE_URL"),
        os.getenv("EAGLEHOUND_MODEL"),
        os.getenv("EAGLEHOUND_API_KEY", ""),
        ws_url=os.getenv("EAGLEHOUND_WS_URL"),
        basalt_url=os.getenv("EAGLEHOUND_BASALT_URL"),
        video_path=os.getenv("EAGLEHOUND_VIDEO_PATH"),
        compact_every=int(os.getenv("EAGLEHOUND_COMPACT_EVERY") or 0) or None,
        window_title=os.getenv("EAGLEHOUND_WINDOW_TITLE"),
        keymap_path=os.getenv("EAGLEHOUND_KEYMAP"),
    )
