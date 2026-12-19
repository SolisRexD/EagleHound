"""Basalt flow inference session for the basalt serve /v1/stream/session protocol."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import zlib
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .body import Observation, ToolDefinition, ToolResult
from .inference import InferenceEvent, SessionError, TextDelta, ToolCallRequest, TurnFinished

FRAME_CLOSE_TEXT = "\n<|im_end|>\n<|im_start|>assistant\n"

DEFAULT_OBSERVER_GRAMMAR: Mapping[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "changed": {"type": "boolean"},
    },
    "required": ["summary", "changed"],
}

OBSERVER_INSTRUCTIONS = (
    "You are a real-time visual observer watching one continuous video stream from an embodied "
    "agent's body. Each new frame continues the same timeline. For every step reply with exactly "
    'one JSON object {"summary": "<one short sentence about what is visible>", '
    '"changed": <true if the scene changed since the last frame>}. '
    "Only state facts supported by the current or recent frames; never invent unseen objects, "
    "rooms, or progress. Keep summaries short and concrete."
)


class BasaltFlowSession:
    """One persistent basalt flow session with latest-frame-wins flow control."""

    def __init__(
        self,
        url: str,
        api_key: str = "",
        *,
        connect_timeout: float = 10.0,
        max_new: int = 48,
        step_effort: str = "off",
        compact_every: int = 80,
        token_watermark: int = 24000,
        dedup: bool = True,
        grammar: Mapping[str, Any] | None = None,
        websocket: Any | None = None,
    ):
        self.url = _session_url(url)
        self.api_key = api_key
        self.connect_timeout = connect_timeout
        self.max_new = max(1, int(max_new))
        self.step_effort = step_effort if step_effort in {"off", "low"} else "off"
        self.compact_every = max(0, int(compact_every))
        self.token_watermark = max(0, int(token_watermark))
        self.dedup = dedup
        self.grammar = dict(grammar) if grammar is not None else dict(DEFAULT_OBSERVER_GRAMMAR)
        self._websocket = websocket
        self._reader_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._events: asyncio.Queue[InferenceEvent | None] = asyncio.Queue()
        self._ready = asyncio.Event()
        self._closed = False
        self._started = False
        self._turn_id = 0
        self._active_turn_id: int | None = None
        self._turn_in_flight = False
        self._aborted_finishes = 0
        self._pending_obs: Observation | None = None
        self._frame_count = 0
        self._recent_text = ""
        self._last_frame_sha = ""
        self._tool_call_count = 0
        self._system_text = OBSERVER_INSTRUCTIONS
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
                self.url, additional_headers=headers, open_timeout=self.connect_timeout
            )
        self._started = True
        system = OBSERVER_INSTRUCTIONS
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
                "max_new": self.max_new,
            }
        )
        try:
            await asyncio.wait_for(self._ready.wait(), self.connect_timeout)
        except TimeoutError as exc:
            raise RuntimeError("Basalt flow session did not become ready") from exc

    async def push_observation(self, observation: Observation) -> None:
        self._ensure_started()
        self._pending_obs = observation

    async def commit_observation(self) -> None:
        self._ensure_started()
        if self._turn_in_flight:
            return
        await self._flush_pending()

    async def push_tool_result(self, result: ToolResult) -> None:
        await self.push_user_message(f"[tool {result.name}] {result.output}")

    async def push_user_message(self, message: str) -> None:
        self._ensure_started()
        if self._turn_in_flight:
            await self._interrupt()
        await self._send({"type": "user", "text": message})
        await self._start_step()

    async def cancel_turn(self) -> None:
        if not self._started or self._closed:
            return
        if self._turn_in_flight:
            await self._interrupt()
        self._turn_id += 1

    async def compact(self, summary: str) -> None:
        self._ensure_started()
        await self._send({"type": "compact", "summary": summary[:200]})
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

    async def _interrupt(self) -> None:
        self._aborted_finishes += 1
        self._turn_in_flight = False
        self._active_turn_id = None
        await self._send({"type": "interrupt"})

    async def _start_step(self) -> None:
        self._turn_id += 1
        self._active_turn_id = self._turn_id
        self._turn_in_flight = True
        await self._send({"type": "step", "max_new": self.max_new, "effort": self.step_effort})

    async def _flush_pending(self) -> None:
        observation = self._pending_obs
        if observation is None or self._turn_in_flight or self._closed:
            return
        self._pending_obs = None
        fmt, width, height, data = _observation_payload(observation)
        if data is None:
            return
        digest = hashlib.sha256(data).hexdigest()
        if self.dedup and digest == self._last_frame_sha:
            return
        self._last_frame_sha = digest
        async with self._send_lock:
            await self._websocket.send(
                json.dumps(
                    {
                        "type": "frame",
                        "fmt": fmt,
                        "w": width,
                        "h": height,
                        "text": FRAME_CLOSE_TEXT,
                        "bytes": len(data),
                    },
                    ensure_ascii=False,
                )
            )
            await self._websocket.send(data)
        self._frame_count += 1
        await self._start_step()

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
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any reader failure must surface and reconnect, never die silently
            if self._closed:
                return
            await self._events.put(SessionError(f"basalt flow connection lost: {exc}", self._active_turn_id))
            self._turn_in_flight = False
            self._active_turn_id = None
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
                    self.url, additional_headers=headers, open_timeout=self.connect_timeout
                )
                self._reader_task = asyncio.create_task(self._read_loop(), name="eaglehound-basalt-reader")
                await self._send({
                    "type": "start",
                    "system": self._system_text,
                    "tools": self._tools_payload,
                    "grammar": self.grammar,
                    "effort": "off",
                    "max_new": self.max_new,
                })
                await asyncio.wait_for(self._ready.wait(), self.connect_timeout)
                self._ready.clear()
                self._turn_in_flight = False
                self._aborted_finishes = 0
                self._pending_obs = None
                await self._events.put(SessionError("basalt flow reconnected", None))
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S112 - retry loop: transient connect/start failures are expected
                continue

    async def _handle_message(self, raw: str | bytes) -> None:
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            await self._events.put(SessionError(f"Malformed basalt flow event: {exc}"))
            return
        if not isinstance(payload, Mapping):
            return
        event_type = str(payload.get("type", ""))
        if event_type == "ready":
            self._ready.set()
            return
        if event_type in {"frame_ok", "user_ok", "compact_ok"}:
            return
        if event_type in {"text_delta", "reasoning_delta"}:
            if self._aborted_finishes > 0 or self._active_turn_id is None:
                return
            text = str(payload.get("text", ""))
            if not text:
                return
            if event_type == "text_delta":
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
            if self._aborted_finishes > 0:
                self._aborted_finishes -= 1
                return
            turn_id = self._active_turn_id
            if turn_id is None:
                return
            self._turn_in_flight = False
            self._active_turn_id = None
            metrics = payload.get("metrics")
            reason = "completed"
            prompt_tokens = 0
            if isinstance(metrics, Mapping):
                reason = str(metrics.get("finish") or "completed")
                prompt_tokens = int(metrics.get("prompt_tokens") or 0)
            if (self.compact_every and self._frame_count >= self.compact_every) or (
                self.token_watermark and prompt_tokens >= self.token_watermark
            ):
                await self.compact(self._recent_text or "stream summary")
            await self._flush_pending()
            await self._events.put(TurnFinished(turn_id, reason))
            return
        if event_type == "error":
            message = payload.get("message", "basalt flow inference error")
            self._turn_in_flight = False
            self._active_turn_id = None
            await self._events.put(SessionError(str(message), self._active_turn_id))

    def _ensure_started(self) -> None:
        if not self._started or self._closed or self._websocket is None:
            raise RuntimeError("Basalt flow session is not started")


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
