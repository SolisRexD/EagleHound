"""Persistent JSON WebSocket inference session."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import suppress
from typing import Any

from .body import Observation, ToolDefinition, ToolResult
from .inference import InferenceEvent, SessionError, TextDelta, ToolCallRequest, TurnFinished


class WebSocketInferenceSession:
    """Keep one inference conversation open while observations keep changing.

    The wire format is deliberately small and JSON based. Control messages are
    queued in order; observations use a single-slot mailbox, so a slow socket
    never accumulates stale frames.
    """

    def __init__(
        self,
        url: str,
        model: str,
        api_key: str = "",
        *,
        connect_timeout: float = 10.0,
        websocket: Any | None = None,
    ):
        self.url = url
        self.model = model
        self.api_key = api_key
        self.connect_timeout = connect_timeout
        self._websocket = websocket
        self._owns_websocket = websocket is None
        self._writer_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._condition = asyncio.Condition()
        self._controls: list[dict[str, Any] | None] = []
        self._latest_observation: Observation | None = None
        self._events: asyncio.Queue[InferenceEvent | None] = asyncio.Queue()
        self._closed = False
        self._started = False
        self._turn_id = 0
        self._current_turn_id = 0
        self._pending_tool_calls: dict[str, dict[str, Any]] = {}

    async def start(self, task: str, tools: Sequence[ToolDefinition]) -> None:
        if self._started:
            raise RuntimeError("WebSocket inference session is already started")
        if self._websocket is None:
            try:
                import websockets
            except ImportError as exc:
                raise RuntimeError(
                    "WebSocket support requires the optional 'realtime' dependency"
                ) from exc
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
            self._websocket = await websockets.connect(
                self.url,
                additional_headers=headers,
                open_timeout=self.connect_timeout,
            )
        self._started = True
        self._writer_task = asyncio.create_task(self._write_loop())
        self._reader_task = asyncio.create_task(self._read_loop())
        await self._queue_control(
            {
                "type": "session.start",
                "model": self.model,
                "task": task,
                "tools": [_tool_schema(tool) for tool in tools],
            }
        )

    async def push_observation(self, observation: Observation) -> None:
        self._ensure_started()
        async with self._condition:
            self._latest_observation = observation
            self._condition.notify()

    async def push_tool_result(self, result: ToolResult) -> None:
        self._ensure_started()
        self._turn_id += 1
        self._current_turn_id = self._turn_id
        await self._queue_control(
            {
                "type": "input.tool_result",
                "turn_id": self._current_turn_id,
                "call_id": result.call_id,
                "name": result.name,
                "output": result.output,
                "success": result.success,
                "cancelled": result.cancelled,
            }
        )

    async def push_user_message(self, message: str) -> None:
        self._ensure_started()
        self._turn_id += 1
        self._current_turn_id = self._turn_id
        await self._queue_control(
            {
                "type": "input.user_message",
                "turn_id": self._current_turn_id,
                "message": message,
            }
        )

    async def cancel_turn(self) -> None:
        if not self._started or self._closed:
            return
        self._turn_id += 1
        self._current_turn_id = self._turn_id
        self._pending_tool_calls.clear()
        await self._queue_control(
            {"type": "turn.cancel", "turn_id": self._current_turn_id}
        )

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
        async with self._condition:
            self._controls.append(None)
            self._condition.notify_all()
        tasks = [task for task in (self._writer_task, self._reader_task) if task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._websocket is not None and self._owns_websocket:
            with suppress(Exception):
                await self._websocket.close()
        await self._events.put(None)
        self._started = False

    async def _queue_control(self, message: dict[str, Any]) -> None:
        async with self._condition:
            self._controls.append(message)
            self._condition.notify()

    async def _write_loop(self) -> None:
        assert self._websocket is not None
        try:
            while not self._closed:
                async with self._condition:
                    await self._condition.wait_for(
                        lambda: self._closed or self._controls or self._latest_observation is not None
                    )
                    if self._closed:
                        return
                    if self._controls:
                        message = self._controls.pop(0)
                    else:
                        observation = self._latest_observation
                        self._latest_observation = None
                        assert observation is not None
                        message = _observation_message(observation)
                await self._websocket.send(json.dumps(message, ensure_ascii=False))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._events.put(SessionError(str(exc), self._current_turn_id or None))

    async def _read_loop(self) -> None:
        assert self._websocket is not None
        try:
            async for raw in self._websocket:
                await self._handle_message(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closed:
                await self._events.put(SessionError(str(exc), self._current_turn_id or None))

    async def _handle_message(self, raw: str | bytes) -> None:
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            await self._events.put(SessionError(f"Malformed WebSocket event: {exc}"))
            return
        if not isinstance(payload, Mapping):
            return
        event_type = str(payload.get("type", ""))
        turn_id = _turn_id(payload, self._current_turn_id)
        if event_type in {"text", "text.delta", "response.output_text.delta", "output_text.delta"}:
            text = payload.get("text", payload.get("delta", ""))
            if text:
                await self._events.put(TextDelta(str(text), turn_id))
            return
        if event_type in {"tool_call", "function_call", "response.function_call"}:
            await self._emit_tool_call(payload, turn_id)
            return
        if event_type == "response.output_item.added":
            item = payload.get("item", {})
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                call_id = str(item.get("call_id", item.get("id", "")))
                self._pending_tool_calls[call_id] = {
                    "call_id": call_id,
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", ""),
                }
            return
        if event_type == "response.output_item.done":
            item = payload.get("item", {})
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                call_id = str(item.get("call_id", item.get("id", "")))
                merged = self._pending_tool_calls.pop(call_id, {})
                merged.update(item)
                await self._emit_tool_call(merged, turn_id)
            return
        if event_type == "response.function_call_arguments.delta":
            call_id = str(payload.get("call_id", payload.get("item_id", "")))
            entry = self._pending_tool_calls.setdefault(
                call_id, {"call_id": call_id, "name": payload.get("name", ""), "arguments": ""}
            )
            entry["arguments"] += str(payload.get("delta", ""))
            return
        if event_type == "response.function_call_arguments.done":
            call_id = str(payload.get("call_id", payload.get("item_id", "")))
            entry = self._pending_tool_calls.pop(call_id, None) or {
                "call_id": call_id,
                "name": payload.get("name", ""),
            }
            entry["arguments"] = payload.get("arguments", entry.get("arguments", "{}"))
            await self._emit_tool_call(entry, turn_id)
            return
        if event_type in {"turn.finished", "turn.completed", "response.done", "response.completed"}:
            await self._events.put(TurnFinished(turn_id, str(payload.get("reason", "completed"))))
            return
        if event_type in {"error", "response.error"}:
            await self._events.put(SessionError(str(payload.get("message", "inference error")), turn_id))

    async def _emit_tool_call(self, payload: Mapping[str, Any], turn_id: int) -> None:
        name = str(payload.get("name", ""))
        if not name:
            return
        arguments = payload.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}
        if not isinstance(arguments, Mapping):
            arguments = {}
        await self._events.put(
            ToolCallRequest(
                str(payload.get("call_id", payload.get("id", f"call-{turn_id}"))),
                name,
                dict(arguments),
                turn_id,
            )
        )

    def _ensure_started(self) -> None:
        if not self._started or self._closed or self._websocket is None:
            raise RuntimeError("WebSocket inference session is not started")


def _observation_message(observation: Observation) -> dict[str, Any]:
    message: dict[str, Any] = {
        "type": "input.frame",
        "frame_id": observation.frame_id,
        "metadata": dict(observation.metadata),
    }
    if observation.image is not None:
        message["image_base64"] = base64.b64encode(observation.image).decode("ascii")
    return message


def _tool_schema(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": dict(tool.parameters),
    }


def _turn_id(payload: Mapping[str, Any], fallback: int) -> int:
    try:
        return int(payload.get("turn_id", fallback))
    except (TypeError, ValueError):
        return fallback
