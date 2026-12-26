"""Lightweight three-column desktop demo for the Agent runtime."""

from __future__ import annotations

import base64
import json
import os
import queue
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from .adapters import FakeInferenceSession
from .basalt_flow import BasaltFlowSession, _text_similarity
from .body import FakeBody
from .game_body import (
    DEFAULT_DESKTOP_KEYS,
    GameBody,
    KeyMap,
    WindowsInputDriver,
    WindowsScreenCapturer,
    _encode_png,
    enable_windows_dpi_awareness,
)
from .http import HTTPInferenceSession
from .observer import ObserverBody, VideoCapturer
from .runtime import Agent, AgentController, AgentEvent
from .vision import format_vision
from .websocket import WebSocketInferenceSession

DEFAULT_TASK = "在当前身体中观察并执行用户要求"

TASK_PRESETS: dict[str, str] = {
    "hollow_knight": (
        "当前画面是横版动作冒险游戏《空洞骑士》(Hollow Knight)。"
        "请用游戏术语准确观察：主角为白色面具的小骑士，武器为骨钉；"
        "左上角依次为灵魂容器（圆形液体量）、血量面具数量（白面具/空面具）和吉欧货币数；"
        "重点关注小骑士在屏幕中的具体位置、面朝方向（左/右）与动作（站立/奔跑/跳跃/冲刺/挥砍/下劈/施法/聚集回血），"
        "以及敌人/Boss 类型与攻击前摇、尖刺/平台/长椅/可交互物、当前区域名与菜单选项。"
        "注意横版镜头跟随主角移动时背景会反方向滚动，请以小骑士自身朝向和相对地面的位移判断移动方向。"
    ),
}


def resolve_task(task: str | None = None, preset: str | None = None) -> str:
    if task and task.strip():
        return task.strip()
    if preset:
        key = preset.strip().lower().replace("-", "_")
        if key in TASK_PRESETS:
            return TASK_PRESETS[key]
    return DEFAULT_TASK


class AgentApp:
    def __init__(
        self,
        root: tk.Tk,
        session=None,
        body=None,
        *,
        poll_interval_ms: int = 1000,
        commit_on_observation: bool = False,
        task: str | None = None,
    ):
        self.root = root
        self.root.title("EagleHound Agent")
        self.root.geometry("1280x760")
        self._image = None
        self._poll_interval_ms = max(50, int(poll_interval_ms))
        self._turn_buffers: dict[int, str] = {}
        self._event_queue: queue.SimpleQueue[AgentEvent] = queue.SimpleQueue()
        self._seen_any_summary = False
        self._expect_user_reply = False
        self._last_displayed_summary = ""
        self._last_frame_id = 0
        self._log_dir = Path("runs") / f"live_{time.strftime('%Y%m%d_%H%M%S')}"
        self._jsonl_file = None
        self._md_file = None
        self._open_transcript()
        self._build_layout()
        self._controller = AgentController(
            Agent(
                session or FakeInferenceSession(),
                body or FakeBody(),
                on_event=self._on_agent_event,
                commit_on_observation=commit_on_observation,
            )
        )
        self._controller.start(task or DEFAULT_TASK)
        self.root.after(20, self._drain_events)
        self.root.after(self._poll_interval_ms, self._poll_observation)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _open_transcript(self) -> None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            self._jsonl_file = (self._log_dir / "transcript.jsonl").open("a", encoding="utf-8")
            self._md_file = (self._log_dir / "transcript.md").open("a", encoding="utf-8")
            self._md_file.write(f"# EagleHound Live Transcript ({time.strftime('%Y-%m-%d %H:%M:%S')})\n\n")
            self._md_file.flush()
        except OSError:
            self._jsonl_file = None
            self._md_file = None

    def _record(self, record: dict, md_line: str) -> None:
        if self._jsonl_file is not None:
            try:
                self._jsonl_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                self._jsonl_file.flush()
            except OSError:
                pass
        if self._md_file is not None:
            try:
                self._md_file.write(md_line + "\n")
                self._md_file.flush()
            except OSError:
                pass

    def _append_chat(self, line: str) -> None:
        self.chat.configure(state="normal")
        self.chat.insert(tk.END, line + "\n")
        self.chat.see(tk.END)
        self.chat.configure(state="disabled")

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
        self.events.insert(tk.END, f"log: {self._log_dir / 'transcript.md'}")

        self.canvas = tk.Canvas(view, background="#111827", highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.view_status = ttk.Label(view, text="等待身体观察")
        self.view_status.grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.vision_status = ttk.Label(view)
        self.vision_status.grid(row=2, column=0, sticky="w")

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
        self._event_queue.put(event)

    def _drain_events(self) -> None:
        try:
            while True:
                event = self._event_queue.get_nowait()
                self._render_event(event)
        except queue.Empty:
            pass
        self.root.after(20, self._drain_events)

    def _append_event_list(self, text: str) -> None:
        self.events.insert(tk.END, text)
        if self.events.size() > 500:
            self.events.delete(0, self.events.size() - 500)
        self.events.see(tk.END)

    def _render_event(self, event: AgentEvent) -> None:
        ts = time.strftime("%H:%M:%S")
        if event.kind == "text":
            tid = event.turn_id if event.turn_id is not None else -1
            self._turn_buffers[tid] = self._turn_buffers.get(tid, "") + event.message
            if len(self._turn_buffers) > 16:
                for old_tid in sorted(self._turn_buffers)[:-8]:
                    self._turn_buffers.pop(old_tid, None)
            return
        if event.kind == "turn_finished":
            tid = event.turn_id if event.turn_id is not None else -1
            raw = self._turn_buffers.pop(tid, "").strip()
            summary, key_event, changed = _parse_observer_reply(raw)
            tag = "关键" if key_event else ("变化" if changed else ("静止" if changed is False else "回复"))
            event_prefix = f"[{key_event}] " if key_event else ""
            body_text = summary or raw
            line = f"[{ts} | T{tid} | {tag}] {event_prefix}{body_text}"
            if event.data:
                self.vision_status.configure(text=format_vision(event.data))
            self._record(
                {
                    "ts": ts,
                    "kind": "turn",
                    "turn_id": tid,
                    "frame_id": self._last_frame_id,
                    "changed": changed,
                    "key_event": key_event,
                    "summary": summary,
                    "raw": raw,
                    "reason": event.message,
                    **event.data,
                },
                f"- **{line}**",
            )
            is_duplicate = (
                bool(summary)
                and bool(self._last_displayed_summary)
                and _text_similarity(summary, self._last_displayed_summary) >= 0.90
            )
            should_display = (
                self._expect_user_reply
                or not self._seen_any_summary
                or (bool(key_event) and changed is True and not is_duplicate)
                or (changed is True and not is_duplicate)
                or (changed is None and not is_duplicate and bool(body_text))
            )
            if should_display:
                self._seen_any_summary = True
                self._expect_user_reply = False
                if summary:
                    self._last_displayed_summary = summary
                self._append_chat(line)
            self._append_event_list(line)
            return
        if event.kind in {"user", "tool_finished", "error", "cancelled"}:
            if event.kind == "user":
                self._expect_user_reply = True
            line = f"[{ts} | {event.kind}] {event.message}"
            self._append_chat(line)
            self._record({"ts": ts, "kind": event.kind, "message": event.message}, f"- `{event.kind}` [{ts}]: {event.message}")
        self._append_event_list(f"{event.kind}: {event.message}")
        observation = event.data.get("observation")
        if observation is not None:
            self._last_frame_id = observation.frame_id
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
        for handle in (self._jsonl_file, self._md_file):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
        self._jsonl_file = self._md_file = None
        self.root.destroy()


def _parse_observer_reply(raw: str) -> tuple[str, str, bool | None]:
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("summary"), str):
            ch = obj.get("changed")
            key_event = str(obj.get("key_event") or "").strip()
            if key_event in {"无", "无变化", "静止"}:
                key_event = ""
            return obj["summary"].strip(), key_event, (bool(ch) if isinstance(ch, bool) else None)
    except (ValueError, TypeError):
        pass
    return raw, "", None


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def run_gui(
    base_url: str | None = None,
    model: str | None = None,
    api_key: str = "",
    *,
    stream: bool = False,
    endpoint: str = "/responses",
    ws_url: str | None = None,
    basalt_url: str | None = None,
    vision_mode: str = "off",
    video_path: str | None = None,
    compact_every: int | None = None,
    window_title: str | None = None,
    keymap_path: str | None = None,
    poll_interval_ms: int | None = None,
    max_side: int | None = None,
    max_new: int | None = None,
    diff_threshold: float | None = None,
    idle_heartbeat_s: float | None = None,
    task: str | None = None,
    preset: str | None = None,
) -> int:
    enable_windows_dpi_awareness()
    root = tk.Tk()
    session = None
    body = None
    commit_on_observation = False
    if basalt_url:
        session = BasaltFlowSession(
            basalt_url,
            api_key,
            vision_mode=vision_mode,
            max_new=max_new if max_new is not None else 160,
            compact_every=compact_every if compact_every is not None else 60,
            min_frame_diff=diff_threshold if diff_threshold is not None else 1.0,
            idle_heartbeat_s=idle_heartbeat_s if idle_heartbeat_s is not None else 2.0,
        )
        capture_side = max_side if max_side is not None else (1024 if vision_mode != "off" else 672)
        capturer = (
            VideoCapturer(video_path, width=1024, height=576)
            if video_path and vision_mode != "off"
            else VideoCapturer(video_path)
            if video_path
            else WindowsScreenCapturer(window_title, image_format="rgb", max_side=capture_side)
        )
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
        task=resolve_task(task, preset),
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
        vision_mode=os.getenv("EAGLEHOUND_VISION_MODE", "off"),
        video_path=os.getenv("EAGLEHOUND_VIDEO_PATH"),
        compact_every=_env_int("EAGLEHOUND_COMPACT_EVERY", 0) or None,
        window_title=os.getenv("EAGLEHOUND_WINDOW_TITLE"),
        keymap_path=os.getenv("EAGLEHOUND_KEYMAP"),
        poll_interval_ms=_env_int("EAGLEHOUND_POLL_MS", 0) or None,
        max_side=_env_int("EAGLEHOUND_MAX_SIDE", 0) or None,
        max_new=_env_int("EAGLEHOUND_MAX_NEW", 0) or None,
        diff_threshold=_env_float("EAGLEHOUND_DIFF_THRESHOLD", 1.0),
        idle_heartbeat_s=_env_float("EAGLEHOUND_IDLE_HEARTBEAT", 2.0),
        task=os.getenv("EAGLEHOUND_TASK"),
        preset=os.getenv("EAGLEHOUND_PRESET"),
    )
