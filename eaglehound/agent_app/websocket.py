"""vLLM-Omni OpenAI Realtime WebSocket inference session."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import suppress
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .action_parser import RILStreamParser
from .body import Observation, ToolDefinition, ToolResult
from .inference import InferenceEvent, SessionError, TextDelta, ToolCallRequest, TurnFinished


class WebSocketInferenceSession:
    """Keep one vLLM-Omni Realtime session open for a visual Agent."""

    MAX_IMAGE_ITEMS = 8

    def __init__(
        self,
        url: str,
        model: str,
        api_key: str = "",
        *,
        connect_timeout: float = 10.0,
        max_output_tokens: int = 128,
        websocket: Any | None = None,
    ):
        self.url = url
        self.model = model
        self.api_key = api_key
        self.connect_timeout = connect_timeout
        self.max_output_tokens = max(1, int(max_output_tokens))
        self._websocket = websocket
        self._reader_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._events: asyncio.Queue[InferenceEvent | None] = asyncio.Queue()
        self._ready = asyncio.Event()
        self._closed = False
        self._started = False
        self._task = ""
        self._tools: tuple[ToolDefinition, ...] = ()
        self._turn_id = 0
        self._active_turn_id: int | None = None
        self._response_active = False
        self._response_id: str | None = None
        self._awaiting_tool_result = False
        self._tool_calls: dict[str, dict[str, str]] = {}
        self._emitted_tool_calls: set[str] = set()
        self._action_text = ""
        self._last_server_event_seq = 0
        self._tool_mode = "declared"
        self._ril = RILStreamParser()
        self._last_action_at: float | None = None
        self._last_action_summary = "none"

    async def start(self, task: str, tools: Sequence[ToolDefinition]) -> None:
        if self._started:
            raise RuntimeError("WebSocket inference session is already started")
        self._task = task
        self._tools = tuple(tools)
        if self._websocket is None:
            try:
                import websockets
            except ImportError as exc:
                raise RuntimeError(
                    "WebSocket support requires the optional 'realtime' dependency"
                ) from exc
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
            self._websocket = await websockets.connect(
                _defer_realtime_autostart(self.url),
                additional_headers=headers,
                open_timeout=self.connect_timeout,
            )
        self._started = True
        self._reader_task = asyncio.create_task(self._read_loop(), name="eaglehound-realtime-reader")
        await self._send(
            {
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "model": self.model,
                    "modalities": ["text"],
                    "input_audio_format": "pcm16",
                    "output_audio_format": "pcm16",
                    "sample_rate_hz": 16000,
                    "audio": {
                        "input": {"sample_rate_hz": 16000},
                        "output": {"sample_rate_hz": 24000},
                    },
                    "turn_detection": None,
                    "instructions": self._instructions(task),
                    "max_output_tokens": self.max_output_tokens,
                    "extra_body": {
                        "auto_response": True,
                        "duplex_initial_user_text": (
                            f"Task: {task.strip()}" if task.strip() else ""
                        ),
                    },
                },
            }
        )
        try:
            await asyncio.wait_for(self._ready.wait(), self.connect_timeout)
        except TimeoutError as exc:
            raise RuntimeError("vLLM-Omni Realtime session did not become ready") from exc

    async def push_observation(self, observation: Observation) -> None:
        self._ensure_started()
        if observation.image is None:
            return
        payload = {
                "type": "input_audio_buffer.append",
                "audio": "",
                "format": "pcm_f32le",
                "sample_rate_hz": 16000,
                "video_frames": [base64.b64encode(observation.image).decode("ascii")],
                "text": self._action_context(),
            }
        await self._send(payload)

    async def commit_observation(self) -> None:
        self._ensure_started()
        await self._send(
            {
                "type": "input_audio_buffer.commit",
                "response_create": True,
            }
        )

    async def push_tool_result(self, result: ToolResult) -> None:
        self._ensure_started()
        if self._tool_mode == "none":
            self._awaiting_tool_result = False
            return
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": result.call_id,
                    "output": result.output,
                },
            }
        )
        self._awaiting_tool_result = False

    async def push_user_message(self, message: str) -> None:
        self._ensure_started()
        await self._send(
            {
                "type": "input_audio_buffer.append",
                "audio": "",
                "format": "pcm_f32le",
                "sample_rate_hz": 16000,
                "text": message,
            }
        )
        await self.commit_observation()
        self._awaiting_tool_result = False
        self._response_active = False

    async def cancel_turn(self) -> None:
        if not self._started or self._closed:
            return
        self._turn_id += 1
        self._active_turn_id = self._turn_id
        self._awaiting_tool_result = False
        if self._response_active:
            await self._send({"type": "response.cancel"})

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
                await self._send({"type": "session.close"})
            with suppress(Exception):
                await self._websocket.close()
        if self._reader_task:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        await self._events.put(None)

    async def _create_response(self) -> None:
        self._turn_id += 1
        self._active_turn_id = self._turn_id
        self._response_active = True
        self._response_id = None
        await self._send(
            {
                "type": "response.create",
                "response": {
                    "modalities": ["text"],
                    "max_output_tokens": self.max_output_tokens,
                },
            }
        )

    async def _send_text_item(self, text: str) -> None:
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )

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
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            if not self._closed:
                await self._events.put(SessionError(str(exc), self._active_turn_id))

    async def _handle_message(self, raw: str | bytes) -> None:
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            await self._events.put(SessionError(f"Malformed Realtime event: {exc}"))
            return
        if not isinstance(payload, Mapping):
            return
        event_type = str(payload.get("type", ""))
        seq = payload.get("server_event_seq")
        if isinstance(seq, int):
            self._last_server_event_seq = max(self._last_server_event_seq, seq)
        if event_type in {"session.created", "session.updated"}:
            session = payload.get("session", {})
            if isinstance(session, Mapping):
                capabilities = session.get("capabilities", {})
                if isinstance(capabilities, Mapping) and capabilities.get("tool_mode"):
                    self._tool_mode = str(capabilities["tool_mode"])
            self._ready.set()
            return
        if event_type == "response.created":
            response = payload.get("response", {})
            if isinstance(response, Mapping):
                self._response_id = str(response.get("id", "")) or None
            return
        if event_type in {
            "response.output_text.delta",
            "response.output_audio_transcript.delta",
            "output_text.delta",
        }:
            text = payload.get("delta", "")
            if text:
                text = str(text)
                turn_id = self._active_turn_id or self._turn_id
                await self._events.put(TextDelta(text, turn_id))
                await self._parse_action_text(text, turn_id)
            return
        if event_type == "response.function_call_arguments.delta":
            self._remember_tool_delta(payload)
            return
        if event_type == "response.function_call_arguments.done":
            await self._finish_tool_call(payload)
            return
        if event_type == "response.output_item.added":
            item = payload.get("item", {})
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                self._remember_tool_item(item)
            return
        if event_type == "response.output_item.done":
            item = payload.get("item", {})
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                await self._finish_tool_call(item)
            return
        if event_type in {"response.done", "response.completed"}:
            response = payload.get("response", {})
            status = response.get("status") if isinstance(response, Mapping) else None
            self._response_active = False
            reason = str(status or "completed")
            await self._parse_action_text("\n", self._active_turn_id or self._turn_id)
            await self._events.put(TurnFinished(self._active_turn_id or self._turn_id, reason))
            return
        if event_type == "response.listen":
            self._response_active = False
            await self._parse_action_text("\n", self._active_turn_id or self._turn_id)
            await self._events.put(TurnFinished(self._active_turn_id or self._turn_id, "listening"))
            return
        if event_type in {"response.cancelled", "response.canceled"}:
            self._response_active = False
            await self._events.put(TurnFinished(self._active_turn_id or self._turn_id, "cancelled"))
            return
        if event_type == "error":
            error = payload.get("error", payload.get("message", "Realtime inference error"))
            if isinstance(error, Mapping):
                error = error.get("message", error.get("code", "Realtime inference error"))
            await self._events.put(SessionError(str(error), self._active_turn_id))

    async def _parse_action_text(self, delta: str, turn_id: int) -> None:
        ril_events = self._ril.feed(delta)
        for action in ril_events:
            call_id = f"ril-{turn_id}-{len(self._emitted_tool_calls) + 1}"
            if call_id in self._emitted_tool_calls:
                continue
            self._emitted_tool_calls.add(call_id)
            self._last_action_at = time.monotonic()
            self._last_action_summary = action.name
            self._awaiting_tool_result = True
            await self._events.put(
                ToolCallRequest(call_id, action.name, dict(action.arguments), turn_id)
            )
        self._action_text = (self._action_text + delta)[-8192:]
        while "\n" in self._action_text:
            line, self._action_text = self._action_text.split("\n", 1)
            line = line.strip()
            if not line.startswith("ACTION "):
                continue
            try:
                payload = json.loads(line[7:].strip())
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, Mapping):
                continue
            name = payload.get("name")
            arguments = payload.get("arguments", {})
            if not isinstance(name, str) or not name or not isinstance(arguments, Mapping):
                continue
            call_id = f"stream-action-{turn_id}-{len(self._emitted_tool_calls) + 1}"
            if call_id in self._emitted_tool_calls:
                continue
            self._emitted_tool_calls.add(call_id)
            self._last_action_at = time.monotonic()
            self._last_action_summary = name
            self._awaiting_tool_result = True
            await self._events.put(ToolCallRequest(call_id, name, dict(arguments), turn_id))

    def _remember_tool_item(self, item: Mapping[str, Any]) -> None:
        key = str(item.get("call_id", item.get("id", "")))
        if not key:
            return
        self._tool_calls[key] = {
            "call_id": key,
            "name": str(item.get("name", "")),
            "arguments": str(item.get("arguments", "")),
        }

    def _remember_tool_delta(self, payload: Mapping[str, Any]) -> None:
        key = str(payload.get("call_id", payload.get("item_id", "")))
        if not key:
            return
        entry = self._tool_calls.setdefault(key, {"call_id": key, "name": "", "arguments": ""})
        if payload.get("name"):
            entry["name"] = str(payload["name"])
        entry["arguments"] += str(payload.get("delta", ""))

    async def _finish_tool_call(self, payload: Mapping[str, Any]) -> None:
        key = str(payload.get("call_id", payload.get("item_id", payload.get("id", ""))))
        entry = self._tool_calls.setdefault(key, {"call_id": key, "name": "", "arguments": ""})
        if payload.get("name"):
            entry["name"] = str(payload["name"])
        if payload.get("arguments") is not None:
            entry["arguments"] = str(payload["arguments"])
        if not entry["name"] or key in self._emitted_tool_calls:
            return
        self._emitted_tool_calls.add(key)
        try:
            arguments = json.loads(entry["arguments"] or "{}")
        except json.JSONDecodeError:
            arguments = {}
        if not isinstance(arguments, Mapping):
            arguments = {}
        self._awaiting_tool_result = True
        await self._events.put(
            ToolCallRequest(
                entry["call_id"],
                entry["name"],
                dict(arguments),
                self._active_turn_id or self._turn_id,
            )
        )

    def _instructions(self, task: str) -> str:
        tool_lines = "\n".join(
            f"- {tool.name}: {json.dumps(dict(tool.parameters), ensure_ascii=False)}"
            for tool in self._tools
        )
        return (
            "You are an embodied visual agent controlling a real body. "
            "Treat every camera image in this Realtime session as one continuous timeline. "
            "Only state facts supported by the current or recent images; never invent unseen enemies, rooms, lore, or progress. "
            "Do not narrate long descriptions. Prefer an action when one is needed. "
            "Use short actions for uncertain movement and run_action_sequence for a deliberate ordered combo. "
            "You have no native function tools. To act, reply with exactly one line and nothing else:\n"
            'ACTION {"name":"<tool>","arguments":{...}}\n'
            "Available tools and their JSON argument schemas:\n"
            + tool_lines
            + "\nExample: ACTION {\"name\":\"press_key\",\"arguments\":{\"key\":\"right\",\"duration\":0.3}}\n"
            "If no action is needed, reply with one short sentence describing only what is visible. "
            f"Current task: {task.strip()}"
        )

    def _action_context(self) -> str:
        if self._last_action_at is None:
            elapsed = "unknown"
        else:
            elapsed = f"{max(0.0, (time.monotonic() - self._last_action_at) * 1000.0):.1f}"
        return (
            "elapsed_ms_since_last_action=" + elapsed + "; "
            "last_action=" + self._last_action_summary + "; "
            "wait for a fresh frame before repeating an action"
        )

    def _ensure_started(self) -> None:
        if not self._started or self._closed or self._websocket is None:
            raise RuntimeError("WebSocket inference session is not started")


def _image_data_url(image: bytes) -> str:
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif image.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif image.startswith(b"BM"):
        mime = "image/bmp"
    else:
        mime = "application/octet-stream"
    return f"data:{mime};base64," + base64.b64encode(image).decode("ascii")


def _tool_schema(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": dict(tool.parameters),
    }


def _defer_realtime_autostart(url: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if "autostart" not in query:
        query["autostart"] = "0"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
