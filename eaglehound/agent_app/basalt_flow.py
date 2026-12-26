"""Basalt flow inference session for the basalt serve /v1/stream/session protocol."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import struct
import time
import zlib
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import suppress
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .body import Observation, ToolDefinition, ToolResult
from .inference import InferenceEvent, SessionError, TextDelta, ToolCallRequest, TurnFinished
from .vision import VisionWindow, negotiate_vision

FRAME_CLOSE_TEXT = "\n<|im_end|>\n<|im_start|>assistant\n"

DEFAULT_OBSERVER_GRAMMAR: Mapping[str, Any] = {
    "kind": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "key_event": {"type": "string"},
            "changed": {"type": "boolean"},
        },
        "required": ["summary", "key_event", "changed"],
        "additionalProperties": False,
    },
}


def _normalize_grammar(grammar: Mapping[str, Any] | None) -> dict[str, Any]:
    if grammar is None:
        return json.loads(json.dumps(DEFAULT_OBSERVER_GRAMMAR))
    spec = dict(grammar)
    if "kind" not in spec:
        return {"kind": "json_schema", "schema": spec}
    return spec


def _ws_connect_kwargs(url: str, headers: Mapping[str, str] | None, timeout: float) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"additional_headers": headers, "open_timeout": timeout}
    host = (urlsplit(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        kwargs["proxy"] = None
    return kwargs


OBSERVER_INSTRUCTIONS = (
    "你是一个具身智能体的实时视觉观察员，正在持续观看连续的游戏或第一人称画面流。"
    "每一帧新画面都延续同一条时间线，画面为完整屏幕视角（未镜像，左即画面左侧，右即画面右侧）。"
    "每次必须严格输出一个 JSON 对象："
    '{"summary": "<用2到3句具体、高信息密度的中文（约45~85字）描述当前画面：'
    "说明主角具体位置、朝向与动作，周围敌人/NPC/交互物与地形障碍，以及左上角血量/灵魂/资源或菜单文字变化>\", "
    '"key_event": "<仅当出现场景切换、进入新区域、遇敌交战、释放技能、受击/回血、NPC对话或菜单选择等关键进展时，'
    '用15字以内概括；普通移动或静止则留空字符串>", '
    '"changed": <相比上一帧画面主体状态有明显变化则为 true，仅背景微动或静止则为 false>}。'
    "严禁使用英文回复，严禁编造画面中不存在的物体或数值；若主角静止或持续同一动作，如实观察当前细节，不要机械复读上一帧原句。"
)


def _text_similarity(left: str, right: str) -> float:
    a = left.strip()
    b = right.strip()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    set_a = {a[i : i + 2] for i in range(len(a) - 1)}
    set_b = {b[i : i + 2] for i in range(len(b) - 1)}
    union = len(set_a | set_b)
    return len(set_a & set_b) / union if union else 0.0


def _rgb_frame_diff(prev: bytes, cur: bytes, *, pixel_delta: int = 18) -> tuple[float, float]:
    """Fast stride-sampled mean absolute channel difference and changed-pixel ratio."""
    total = len(cur)
    if total == 0 or len(prev) != total:
        return 255.0, 1.0
    pixels = total // 3
    if pixels == 0:
        return 255.0, 1.0
    step_pixels = max(1, pixels // 2048)
    step_bytes = step_pixels * 3
    diff_sum = 0
    changed = 0
    samples = 0
    for offset in range(0, total - 2, step_bytes):
        d0 = abs(cur[offset] - prev[offset])
        d1 = abs(cur[offset + 1] - prev[offset + 1])
        d2 = abs(cur[offset + 2] - prev[offset + 2])
        diff_sum += d0 + d1 + d2
        if d0 > pixel_delta or d1 > pixel_delta or d2 > pixel_delta:
            changed += 1
        samples += 1
    if samples == 0:
        return 0.0, 0.0
    return diff_sum / (samples * 3), changed / samples


class _RollingMemory:
    """Preserves pinned user directives and deduplicated milestones across compactions."""

    def __init__(self, *, max_directives: int = 6, max_milestones: int = 10):
        self.max_directives = max(1, int(max_directives))
        self.max_milestones = max(1, int(max_milestones))
        self.user_directives: list[str] = []
        self.milestones: list[str] = []
        self.last_summary: str = ""
        self._last_plain_text: str = ""

    def add_user_directive(self, text: str) -> None:
        cleaned = " ".join(text.strip().split())
        if not cleaned or cleaned.startswith("[tool "):
            return
        if self.user_directives and self.user_directives[-1] == cleaned:
            return
        self.user_directives.append(cleaned[:160])
        if len(self.user_directives) > self.max_directives:
            self.user_directives = self.user_directives[-self.max_directives :]

    def record_turn(self, raw_text: str) -> None:
        cleaned = raw_text.strip()
        if not cleaned:
            return
        self._last_plain_text = cleaned
        parsed = None
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict) and isinstance(obj.get("summary"), str):
                parsed = obj
        except (ValueError, TypeError):
            parsed = None
        if parsed is None:
            self.last_summary = cleaned
            return
        summary = " ".join(parsed["summary"].strip().split())
        if summary:
            self.last_summary = summary
        key_event = " ".join(str(parsed.get("key_event") or "").strip().split())
        changed = parsed.get("changed")
        candidate = ""
        if changed is not False and key_event and key_event not in {"无", "无变化", "静止"}:
            candidate = key_event[:48]
        elif changed is True and summary:
            # Capture major scene shifts even if the model left key_event empty.
            if not self.milestones or _text_similarity(self.milestones[-1], summary) < 0.45:
                candidate = summary[:48]
        if candidate:
            if not self.milestones or _text_similarity(self.milestones[-1], candidate) < 0.7:
                self.milestones.append(candidate)
                if len(self.milestones) > self.max_milestones:
                    self.milestones = self.milestones[-self.max_milestones :]

    def render(self, max_chars: int = 800) -> str:
        budget = max(80, int(max_chars))
        if not self.user_directives and not self.milestones:
            text = self.last_summary or self._last_plain_text or "stream summary"
            return text[:budget]
        sections: list[str] = ["[历史记忆压缩]"]
        if self.user_directives:
            directives = "；".join(self.user_directives)
            sections.append(f"用户长期要求：{directives}")
        if self.milestones:
            events = " -> ".join(self.milestones)
            sections.append(f"关键进展：{events}")
        if self.last_summary:
            sections.append(f"当前状态：{self.last_summary}")
        sections.append("请严格遵循上述用户长期要求并延续时间线观察新画面。")
        rendered = "\n".join(sections)
        if len(rendered) <= budget:
            return rendered
        # Trim milestones from the oldest first while keeping user directives intact.
        kept_milestones = list(self.milestones)
        while kept_milestones and len(rendered) > budget:
            kept_milestones.pop(0)
            parts = ["[历史记忆压缩]"]
            if self.user_directives:
                parts.append(f"用户长期要求：{'；'.join(self.user_directives)}")
            if kept_milestones:
                parts.append(f"关键进展：{' -> '.join(kept_milestones)}")
            if self.last_summary:
                parts.append(f"当前状态：{self.last_summary[:140]}")
            parts.append("请严格遵循上述用户长期要求并延续时间线观察新画面。")
            rendered = "\n".join(parts)
        return rendered[:budget]


class BasaltFlowSession:
    """One persistent basalt flow session with latest-frame-wins flow control."""

    def __init__(
        self,
        url: str,
        api_key: str = "",
        *,
        connect_timeout: float = 10.0,
        max_new: int = 160,
        step_effort: str = "off",
        compact_every: int = 60,
        token_watermark: int = 24000,
        compact_max_chars: int = 800,
        dedup: bool = True,
        min_frame_diff: float = 0.0,
        min_changed_ratio: float = 0.004,
        idle_heartbeat_s: float = 2.0,
        grammar: Mapping[str, Any] | None = None,
        system_prompt: str = OBSERVER_INSTRUCTIONS,
        reconnect: bool = True,
        vision_mode: str = "off",
        vision_exact: bool = False,
        websocket: Any | None = None,
    ):
        self.url = _session_url(url)
        self.api_key = api_key
        self.connect_timeout = connect_timeout
        self.max_new = max(1, int(max_new))
        self.step_effort = step_effort if step_effort in {"off", "low"} else "off"
        self.compact_every = max(0, int(compact_every))
        self.token_watermark = max(0, int(token_watermark))
        self.compact_max_chars = max(200, int(compact_max_chars))
        self.dedup = dedup
        self.min_frame_diff = max(0.0, float(min_frame_diff))
        self.min_changed_ratio = max(0.0, float(min_changed_ratio))
        self.idle_heartbeat_s = max(0.0, float(idle_heartbeat_s))
        self.grammar = _normalize_grammar(grammar)
        self.reconnect = reconnect
        self.vision_mode = vision_mode
        self.vision_exact = vision_exact
        self.vision: VisionWindow | None = None
        self._vision_packet: dict[str, Any] = {}
        self._offered_obs: Observation | None = None
        self._awaiting_latch = False
        self._discard_latches = 0
        self._compacting = False
        self._websocket = websocket
        self._reader_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._events: asyncio.Queue[InferenceEvent | None] = asyncio.Queue()
        self._ready = asyncio.Event()
        self._start_error: str | None = None
        self._has_started_once = False
        self._closed = False
        self._started = False
        self._turn_id = 0
        self._active_turn_id: int | None = None
        self._turn_in_flight = False
        self._aborted_finishes = 0
        self._pending_obs: Observation | None = None
        self._frame_count = 0
        self._current_turn_text = ""
        self._recent_text = ""
        self._memory = _RollingMemory()
        self._last_frame_sha = ""
        self._last_frame_rgb: bytes | None = None
        self._last_frame_sent_at = 0.0
        self._tool_call_count = 0
        self._system_text = system_prompt
        self._tools_payload: list = []

    async def start(self, task: str, tools: Sequence[ToolDefinition]) -> None:
        if self._started:
            raise RuntimeError("Basalt flow session is already started")
        if self._websocket is None:
            try:
                import websockets
            except ImportError as exc:
                raise RuntimeError(
                    "Basalt flow support requires the optional 'realtime' dependency"
                ) from exc
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
            self._websocket = await websockets.connect(
                self.url, **_ws_connect_kwargs(self.url, headers, self.connect_timeout)
            )
        self._started = True
        self._ready.clear()
        self._start_error = None
        system = self._system_text
        if task.strip():
            system += f"\nCurrent task: {task.strip()}"
        self._system_text = system
        self._tools_payload = [
            {"name": tool.name, "description": tool.description, "parameters": dict(tool.parameters)}
            for tool in tools
        ]
        self._reader_task = asyncio.create_task(self._read_loop(), name="eaglehound-basalt-reader")
        await self._send(
            {
                "type": "start",
                "system": system,
                "tools": self._tools_payload,
                "grammar": self.grammar,
                "effort": "off",
                "max_new": 1,
            }
        )
        try:
            await asyncio.wait_for(self._ready.wait(), self.connect_timeout)
        except TimeoutError as exc:
            raise RuntimeError("Basalt flow session did not become ready") from exc
        if self._start_error is not None:
            raise RuntimeError(f"Basalt flow session failed to start: {self._start_error}")
        self._has_started_once = True

    async def push_observation(self, observation: Observation) -> None:
        self._ensure_started()
        async with self._state_lock:
            self._pending_obs = observation

    async def commit_observation(self) -> None:
        self._ensure_started()
        await self._flush_pending()

    async def step_frames(self, frames: Sequence[Observation], *, context: str) -> int:
        """Submit one decision with plain user context and one image or a temporal pair."""
        self._ensure_started()
        if not context.strip() or len(frames) not in (1, 2):
            raise ValueError("A frame decision requires context and one or two images")
        if self.vision:
            async with self._state_lock:
                if self._turn_in_flight or self._pending_obs is not None or self._compacting:
                    raise RuntimeError("A frame decision cannot be queued behind another turn")
                await self._send({"type": "user", "text": context})
                for observation in frames:
                    await self._offer_locked(observation)
                await self._start_step_locked(latch=True)
                return self._turn_id
        fmt, width, height, data = _observation_payload(frames[-1])
        if not data:
            raise ValueError("Missing decision image")
        kind = "frame"
        if len(frames) == 2:
            first_fmt, first_width, first_height, first_data = _observation_payload(frames[0])
            if not first_data or (first_fmt, first_width, first_height) != (fmt, width, height):
                raise ValueError("Frame pair must have matching formats and dimensions")
            kind = "frame_pair"
            data = struct.pack("<I", len(first_data)) + first_data + data
        async with self._state_lock:
            if self._turn_in_flight or self._pending_obs is not None:
                raise RuntimeError("A frame decision cannot be queued behind another turn")
            await self._send({"type": "user", "text": context})
            await self._send_frame_locked(kind, fmt, width, height, data)
            return self._turn_id

    async def push_tool_result(self, result: ToolResult) -> None:
        await self.push_user_message(f"[tool {result.name}] {result.output}")

    async def push_user_message(self, message: str) -> None:
        self._ensure_started()
        async with self._state_lock:
            self._memory.add_user_directive(message)
            if self._turn_in_flight:
                await self._interrupt_locked()
            await self._send({"type": "user", "text": message})
            await self._start_step_locked()

    async def cancel_turn(self) -> None:
        if not self._started or self._closed:
            return
        async with self._state_lock:
            if self._turn_in_flight:
                await self._interrupt_locked()
            self._turn_id += 1

    async def compact(self, summary: str) -> None:
        self._ensure_started()
        async with self._state_lock:
            await self._compact_locked(summary)

    async def _compact_locked(self, summary: str) -> None:
        await self._send({"type": "compact", "summary": summary[: self.compact_max_chars]})
        if self.vision:
            self._compacting = True
            self._offered_obs = None
        self._frame_count = 0
        self._recent_text = ""

    def events(self) -> AsyncIterator[InferenceEvent]:
        return self._events_iterator()

    async def _events_iterator(self) -> AsyncIterator[InferenceEvent]:
        while not self._closed:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._websocket is not None:
            with suppress(Exception):
                await self._send({"type": "end"})
            with suppress(Exception):
                await self._websocket.close()
        if self._reader_task:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        await self._events.put(None)

    async def _interrupt_locked(self) -> None:
        self._turn_in_flight = False
        self._active_turn_id = None
        self._current_turn_text = ""
        if self._awaiting_latch:
            self._discard_latches += 1
            self._awaiting_latch = False
            return
        self._aborted_finishes += 1
        await self._send({"type": "interrupt"})

    def _step_message(self) -> dict[str, Any]:
        return {"type": "step", "max_new": self.max_new, "effort": self.step_effort}

    async def _start_step_locked(
        self, frame: tuple[dict, bytes] | None = None, *, latch: bool = False
    ) -> None:
        self._turn_id += 1
        self._active_turn_id = self._turn_id
        self._turn_in_flight = True
        self._current_turn_text = ""
        self._vision_packet = {}
        try:
            if latch:
                self._awaiting_latch = True
                request: dict[str, Any] = {"type": "vision_latch"}
                if self.vision_exact:
                    request["exact"] = True
                await self._send(request)
                self._frame_count += 1
                return
            async with self._send_lock:
                if frame is not None:
                    header, data = frame
                    await self._websocket.send(json.dumps(header, ensure_ascii=False))
                    await self._websocket.send(data)
                await self._websocket.send(json.dumps(self._step_message()))
        except Exception:
            self._awaiting_latch = False
            self._turn_in_flight = False
            self._active_turn_id = None
            raise

    async def _flush_pending(self) -> None:
        async with self._state_lock:
            await self._flush_pending_locked()

    async def _flush_pending_locked(self) -> None:
        observation = self._pending_obs
        if observation is None or self._closed or self._compacting:
            return
        if self.vision:
            if self._awaiting_latch:
                return
            if self._offered_obs is not observation:
                await self._offer_locked(observation)
                self._offered_obs = observation
            if not self._turn_in_flight:
                self._offered_obs = self._pending_obs = None
                await self._start_step_locked(latch=True)
            return
        if self._turn_in_flight:
            return
        self._pending_obs = None
        fmt, width, height, data = _observation_payload(observation)
        if data is None:
            return
        now = time.monotonic()
        digest = hashlib.sha256(data).hexdigest()
        if self.dedup and digest == self._last_frame_sha:
            return
        if (
            self.dedup
            and self.min_frame_diff > 0.0
            and fmt == "rgb"
            and self._last_frame_rgb is not None
        ):
            mad, changed_ratio = _rgb_frame_diff(self._last_frame_rgb, data)
            if mad < self.min_frame_diff and changed_ratio < self.min_changed_ratio:
                if self.idle_heartbeat_s <= 0.0 or (now - self._last_frame_sent_at) < self.idle_heartbeat_s:
                    return
        self._last_frame_sha = digest
        if fmt == "rgb":
            self._last_frame_rgb = data
        self._last_frame_sent_at = now
        await self._send_frame_locked("frame", fmt, width, height, data)

    async def _offer_locked(self, observation: Observation) -> None:
        assert self.vision
        fmt, width, height, data = _observation_payload(observation)
        if not data:
            raise ValueError("Missing vision image")
        if (width, height) != (1024, 576):
            from PIL import Image

            if fmt == "jpeg":
                with Image.open(BytesIO(data)) as image:
                    rgb = image.convert("RGB")
            else:
                rgb = Image.frombytes("RGB", (width, height), data)
            fmt, width, height = "rgb", 1024, 576
            data = rgb.resize((width, height), Image.Resampling.BILINEAR).tobytes()
        pts = observation.metadata.get("pts_ms", time.monotonic_ns() / 1e6)
        if (
            type(pts) not in (int, float) or not math.isfinite(pts)
            or pts < 0 or pts <= self.vision.last_pts
        ):
            raise ValueError("vision pts_ms must be finite, nonnegative and strictly increasing")
        header = {
            "type": "vision_offer", "fmt": fmt, "w": width, "h": height, "pts_ms": pts,
        }
        async with self._send_lock:
            await self._websocket.send(json.dumps(header))
            await self._websocket.send(data)
        self.vision.last_pts = pts
        self.vision.offers += 1

    async def _send_frame_locked(
        self, kind: str, fmt: str, width: int, height: int, data: bytes
    ) -> None:
        header = {
            "type": kind, "fmt": fmt, "w": width, "h": height,
            "text": FRAME_CLOSE_TEXT, "bytes": len(data),
        }
        await self._start_step_locked((header, data))
        self._frame_count += 1

    async def _send(self, payload: Mapping[str, Any]) -> None:
        if self._websocket is None:
            raise RuntimeError("WebSocket is not connected")
        async with self._send_lock:
            await self._websocket.send(json.dumps(payload, ensure_ascii=False))

    async def _read_loop(self) -> None:
        try:
            assert self._websocket is not None
            async for raw in self._websocket:
                await self._handle_message(raw)
            if not self._closed and not self._ready.is_set():
                self._start_error = self._start_error or "connection closed before ready"
                self._ready.set()
            elif not self._closed:
                await self._events.put(SessionError("basalt flow connection closed", self._active_turn_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any reader failure must surface and reconnect, never die silently
            if self._closed:
                return
            if not self._ready.is_set():
                self._start_error = self._start_error or str(exc)
                self._ready.set()
                if not self._has_started_once:
                    return
            await self._events.put(SessionError(f"basalt flow connection lost: {exc}", self._active_turn_id))
            if self.vision:
                self._ready.clear()
            self._turn_in_flight = False
            self._active_turn_id = None
            self._current_turn_text = ""
            if self.reconnect:
                await self._reconnect()

    async def _reconnect(self) -> None:
        """Re-open the session after a drop: the engine side already tore it down, so start fresh."""
        if not self.url:
            return
        import websockets
        for attempt in range(30):
            if self._closed:
                return
            await asyncio.sleep(min(2.0 + attempt, 10.0))
            try:
                headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
                self._websocket = await websockets.connect(
                    self.url, **_ws_connect_kwargs(self.url, headers, self.connect_timeout)
                )
                self._ready.clear()
                self._start_error = None
                self._reader_task = asyncio.create_task(self._read_loop(), name="eaglehound-basalt-reader")
                await self._send({
                    "type": "start",
                    "system": self._system_text,
                    "tools": self._tools_payload,
                    "grammar": self.grammar,
                    "effort": "off",
                    "max_new": 1,
                })
                await asyncio.wait_for(self._ready.wait(), self.connect_timeout)
                if self._start_error is not None:
                    raise RuntimeError(self._start_error)
                self._turn_in_flight = False
                self._active_turn_id = None
                self._current_turn_text = ""
                self._aborted_finishes = 0
                self._pending_obs = None
                await self._events.put(SessionError("basalt flow reconnected", None))
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S112 - retry loop: transient connect/start failures are expected
                continue

    async def _handle_message(self, raw: str | bytes) -> None:
        payload = json.loads(raw)
        if not isinstance(payload, Mapping) or not isinstance(payload.get("type"), str):
            raise TypeError("Malformed basalt flow event")
        event_type = str(payload.get("type", ""))
        if event_type == "ready":
            fusion = negotiate_vision(self.vision_mode, payload)
            if fusion != "off":
                self.vision = VisionWindow(self.vision_mode, fusion)
                self._awaiting_latch = self._compacting = False
                self._discard_latches = 0
                self._offered_obs = None
            self._ready.set()
            return
        if event_type == "compact_ok" and self.vision:
            async with self._state_lock:
                self.vision = VisionWindow(self.vision_mode, self.vision.fusion)
                self._compacting = False
                await self._flush_pending_locked()
            return
        if event_type == "frame_ok" and self.vision:
            async with self._state_lock:
                if self._discard_latches:
                    self._discard_latches -= 1
                    return
                if not self._awaiting_latch:
                    raise ValueError("Unexpected vision frame_ok")
                self._vision_packet = self.vision.receipt(payload, time.monotonic())
                self._awaiting_latch = False
                await self._send(self._step_message())
                await self._flush_pending_locked()
            return
        if event_type in {"frame_ok", "user_ok", "compact_ok"}:
            return
        if event_type in {"text_delta", "reasoning_delta"}:
            if self._aborted_finishes > 0 or self._active_turn_id is None:
                return
            if event_type == "reasoning_delta" and self.step_effort == "off":
                return
            text = payload.get("text")
            if not isinstance(text, str):
                raise ValueError("Malformed basalt flow delta")
            if not text:
                return
            if event_type == "text_delta":
                self._current_turn_text += text
                self._recent_text = (self._recent_text + text)[-200:]
            await self._events.put(TextDelta(text, self._active_turn_id))
            return
        if event_type == "tool_call":
            if self._aborted_finishes > 0 or self._active_turn_id is None:
                return
            name = payload.get("name")
            arguments = payload.get("arguments", {})
            if not isinstance(name, str) or not name:
                return
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {}
            if not isinstance(arguments, Mapping):
                arguments = {}
            self._tool_call_count += 1
            call_id = f"basalt-{self._active_turn_id}-{self._tool_call_count}"
            await self._events.put(
                ToolCallRequest(call_id, name, dict(arguments), self._active_turn_id)
            )
            return
        if event_type == "turn_finished":
            async with self._state_lock:
                if self._aborted_finishes > 0:
                    self._aborted_finishes -= 1
                    return
                turn_id = self._active_turn_id
                if turn_id is None:
                    return
                if self._awaiting_latch:
                    raise ValueError("turn_finished before vision frame_ok")
                raw_turn = self._current_turn_text
                self._current_turn_text = ""
                self._turn_in_flight = False
                self._active_turn_id = None
                self._memory.record_turn(raw_turn)
                metrics = payload.get("metrics", {})
                if not isinstance(metrics, Mapping):
                    raise TypeError("Malformed basalt flow metrics")
                reason = str(metrics.get("finish") or "completed")
                if self.vision and self._vision_packet:
                    self._vision_packet["dec_hz"] = (
                        self.vision.decision_hz(time.monotonic()) if reason != "cancel" else None
                    )
                prompt_tokens = int(metrics.get("prompt_tokens") or 0)
                if (self.compact_every and self._frame_count >= self.compact_every) or (
                    self.token_watermark and prompt_tokens >= self.token_watermark
                ):
                    await self._compact_locked(self._memory.render(self.compact_max_chars))
                await self._events.put(TurnFinished(turn_id, reason, self._vision_packet))
                await self._flush_pending_locked()
            return
        if event_type == "error":
            async with self._state_lock:
                message = str(payload.get("message", "basalt flow inference error"))
                self._awaiting_latch = False
                turn_id = self._active_turn_id
                self._turn_in_flight = False
                self._active_turn_id = None
                self._current_turn_text = ""
                if not self._ready.is_set():
                    self._start_error = message
                    self._ready.set()
                await self._events.put(SessionError(message, turn_id))
            return
        if event_type != "tool_start":
            raise ValueError("Unexpected basalt flow event")

    def _ensure_started(self) -> None:
        if not self._started or self._closed or self._websocket is None:
            raise RuntimeError("Basalt flow session is not started")
        if self.vision_mode != "off" and (not self._ready.is_set() or self._start_error):
            raise RuntimeError("Vision stream is not ready")


def _session_url(url: str) -> str:
    parts = urlsplit(url)
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
    path = parts.path
    if path in ("", "/"):
        path = "/v1/stream/session"
    return urlunsplit((scheme, parts.netloc, path, parts.query, parts.fragment))


def _observation_payload(observation: Observation) -> tuple[str, int, int, bytes | None]:
    if observation.rgb is not None:
        width, height = observation.width, observation.height
        if width <= 0 or height <= 0 or len(observation.rgb) != width * height * 3:
            raise ValueError("raw RGB observation needs matching width/height")
        return "rgb", width, height, observation.rgb
    image = observation.image
    if image is None:
        return "rgb", 0, 0, None
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height, rgb = png_to_rgb(image)
        return "rgb", width, height, rgb
    if image.startswith(b"\xff\xd8"):
        width, height = _jpeg_size(image)
        return "jpeg", width, height, image
    raise ValueError("observation image must be PNG or JPEG bytes")


def png_to_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Decode a non-interlaced 8-bit grayscale/RGB/RGBA PNG to raw RGB24 bytes."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG image")
    pos = 8
    width = height = channels = 0
    idat = bytearray()
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, depth, color, _comp, _filter, interlace = struct.unpack(">IIBBBBB", chunk)
            if depth != 8 or color not in (0, 2, 6) or interlace != 0:
                raise ValueError("unsupported PNG format: need 8-bit non-interlaced gray/RGB/RGBA")
            channels = {0: 1, 2: 3, 6: 4}[color]
        elif kind == b"IDAT":
            idat += chunk
        elif kind == b"IEND":
            break
    if not width or not height:
        raise ValueError("PNG is missing IHDR")
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    out = bytearray()
    prev = bytearray(stride)
    pos = 0
    for _ in range(height):
        filter_type = raw[pos]
        pos += 1
        row = bytearray(raw[pos : pos + stride])
        pos += stride
        for index in range(stride):
            left = row[index - channels] if index >= channels else 0
            up = prev[index]
            upper_left = prev[index - channels] if index >= channels else 0
            if filter_type == 1:
                row[index] = (row[index] + left) & 0xFF
            elif filter_type == 2:
                row[index] = (row[index] + up) & 0xFF
            elif filter_type == 3:
                row[index] = (row[index] + ((left + up) >> 1)) & 0xFF
            elif filter_type == 4:
                estimate = left + up - upper_left
                da, db, dc = abs(estimate - left), abs(estimate - up), abs(estimate - upper_left)
                predictor = left if da <= db and da <= dc else (up if db <= dc else upper_left)
                row[index] = (row[index] + predictor) & 0xFF
            elif filter_type != 0:
                raise ValueError(f"unknown PNG row filter: {filter_type}")
        if channels == 4:
            rgb_row = bytearray(row)
            del rgb_row[3::4]
            out += rgb_row
        elif channels == 1:
            for value in row:
                out += bytes((value, value, value))
        else:
            out += row
        prev = row
    return width, height, bytes(out)


def _jpeg_size(data: bytes) -> tuple[int, int]:
    pos = 2
    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while pos + 9 < len(data):
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker == 0xFF or marker in {0x01, 0xD8} or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if marker in sof_markers:
            height = int.from_bytes(data[pos + 5 : pos + 7], "big")
            width = int.from_bytes(data[pos + 7 : pos + 9], "big")
            return width, height
        pos += 2 + length
    raise ValueError("could not determine JPEG dimensions")
