"""Lightweight three-column desktop demo for the Agent runtime."""

from __future__ import annotations

import base64
import os
import tkinter as tk
from tkinter import ttk

from .adapters import FakeInferenceSession
from .body import FakeBody
from .game_body import (
    DEFAULT_DESKTOP_KEYS,
    GameBody,
    KeyMap,
    WindowsInputDriver,
    WindowsScreenCapturer,
)
from .http import HTTPInferenceSession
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
    window_title: str | None = None,
    keymap_path: str | None = None,
    poll_interval_ms: int | None = None,
) -> int:
    root = tk.Tk()
    session = None
    body = None
    if ws_url and model:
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
    )
    root.mainloop()
    return 0
