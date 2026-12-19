"""HTTP inference sessions for ordinary and SSE-compatible APIs."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from .body import Observation, ToolDefinition, ToolResult
from .inference import InferenceEvent, SessionError, TextDelta, ToolCallRequest, TurnFinished


class HTTPInferenceSession:
    """Persistent Agent-facing session backed by a request or SSE endpoint."""

    DEFAULT_INSTRUCTIONS = (
        "You are an embodied agent operating a real body. Treat successive observations as one continuous timeline. "
        "Report only facts visible in the current observation; never invent objects, lore, or area names. "
        "Do not write long visual essays. Decide the next action and prefer tool calls when action is needed. "
        "Use short, bounded actions and hold_keys for a planned combination; continue from the next frame. "
        "Unless the user asks for an explanation, emit only a brief status or a tool call."
    )

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        *,
        stream: bool = False,
        endpoint: str = "/responses",
        request_on_observation: bool = False,
        instructions: str | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        parsed = urlsplit(base_url)
        if not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("Provide a base URL without credentials, query or fragment")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("Use HTTPS for remote inference")
        self.endpoint = base_url.rstrip("/") + (endpoint if endpoint.startswith("/") else f"/{endpoint}")
        self.model = model
        self.stream_enabled = stream
        self.request_on_observation = request_on_observation
        self.instructions = instructions or self.DEFAULT_INSTRUCTIONS
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._task = ""
        self._tools: tuple[ToolDefinition, ...] = ()
        self._messages: list[str] = []
        self._latest_observation: Observation | None = None
        self._events: asyncio.Queue[InferenceEvent | None] = asyncio.Queue()
        self._request_task: asyncio.Task[None] | None = None
        self._turn_id = 0
        self._closed = False

    async def start(self, task: str, tools: Sequence[ToolDefinition]) -> None:
        self._task = task
        self._tools = tuple(tools)

    async def push_observation(self, observation: Observation) -> None:
        self._latest_observation = observation
        if self.request_on_observation:
            self._schedule_request()

    async def push_tool_result(self, result: ToolResult) -> None:
        self._messages.append(f"tool {result.name}: {result.output}")
        self._schedule_request()

    async def push_user_message(self, message: str) -> None:
        self._messages.append(message)
        self._schedule_request()

    async def cancel_turn(self) -> None:
        self._turn_id += 1
        if self._request_task and not self._request_task.done():
            self._request_task.cancel()
            await asyncio.gather(self._request_task, return_exceptions=True)
        self._request_task = None

    def _schedule_request(self) -> None:
        if self._closed:
            return
        if self._request_task and not self._request_task.done():
            self._request_task.cancel()
        self._turn_id += 1
        self._request_task = asyncio.create_task(self._request(self._turn_id))

    async def _request(self, turn_id: int) -> None:
        request = self._payload()
        try:
            if self.stream_enabled:
                async with self._client.stream(
                    "POST", self.endpoint, headers=self._headers, json={**request, "stream": True}
                ) as response:
                    response.raise_for_status()
                    await self._read_stream(response, turn_id)
            else:
                response = await self._client.post(self.endpoint, headers=self._headers, json=request)
                response.raise_for_status()
                await self._read_body(response.json(), turn_id)
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            await self._events.put(SessionError(type(exc).__name__, turn_id))
        except httpx.HTTPStatusError as exc:
            await self._events.put(SessionError(f"HTTP {exc.response.status_code}", turn_id))
        except httpx.RequestError as exc:
            await self._events.put(SessionError(type(exc).__name__, turn_id))
        except (ValueError, TypeError, KeyError) as exc:
            await self._events.put(SessionError(f"Malformed inference response: {exc}", turn_id))

    def _payload(self) -> dict:
        observation = self._latest_observation
        context = [f"Task: {self._task}"]
        context.extend(f"User: {message}" for message in self._messages)
        if observation:
            context.append(f"Observation {observation.frame_id}: {observation.description}")
        text = "\n".join(context)
        text_part_type = "text" if self._is_chat_endpoint else "input_text"
        content: list[dict[str, Any]] = [{"type": text_part_type, "text": text}]
        if observation and observation.image:
            image_url = _image_data_url(observation.image)
            if self._is_chat_endpoint:
                content.append({"type": "image_url", "image_url": {"url": image_url}})
            else:
                content.append({"type": "input_image", "image_url": image_url})
        if self._is_chat_endpoint:
            payload = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": self.instructions},
                    {"role": "user", "content": content},
                ],
                "stream": False,
            }
            if self._tools:
                payload["tools"] = [{"type": "function", "function": _tool_schema(tool)} for tool in self._tools]
            return payload
        payload = {
            "model": self.model,
            "instructions": self.instructions,
            "input": [{"role": "user", "content": content}],
            "store": False,
        }
        if self._tools:
            payload["tools"] = [{"type": "function", **_tool_schema(tool)} for tool in self._tools]
        return payload

    @property
    def _is_chat_endpoint(self) -> bool:
        return self.endpoint.rstrip("/").endswith("/chat/completions")

    async def _read_body(self, body: dict, turn_id: int) -> None:
        if self._is_chat_endpoint:
            choices = body.get("choices", [])
            message = choices[0].get("message", {}) if choices else {}
            content = message.get("content") or ""
            if content:
                await self._events.put(TextDelta(content, turn_id))
            for call in message.get("tool_calls", []) or []:
                function = call.get("function", {})
                await self._events.put(
                    ToolCallRequest(
                        call.get("id", f"call-{turn_id}"),
                        function.get("name", ""),
                        _json_arguments(function.get("arguments", {})),
                        turn_id,
                    )
                )
        else:
            content = body.get("output_text") or _response_text(body)
            if content:
                await self._events.put(TextDelta(content, turn_id))
            for item in body.get("output", []) or []:
                if item.get("type") != "function_call":
                    continue
                await self._events.put(
                    ToolCallRequest(
                        item.get("call_id", item.get("id", f"call-{turn_id}")),
                        item.get("name", ""),
                        _json_arguments(item.get("arguments", {})),
                        turn_id,
                    )
                )
        await self._events.put(TurnFinished(turn_id))

    async def _read_stream(self, response: httpx.Response, turn_id: int) -> None:
        event_name = ""
        pending_calls: dict[str, dict[str, Any]] = {}
        async for line in response.aiter_lines():
            if not line:
                event_name = ""
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                break
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            event_type = data.get("type") or event_name or data.get("object", "")
            if event_type in {"response.output_text.delta", "output_text.delta"}:
                delta = data.get("delta", "")
                if delta:
                    await self._events.put(TextDelta(delta, turn_id))
            elif event_type == "chat.completion.chunk":
                choices = data.get("choices", [])
                delta = choices[0].get("delta", {}) if choices else {}
                if delta.get("content"):
                    await self._events.put(TextDelta(delta["content"], turn_id))
                for call in delta.get("tool_calls", []) or []:
                    index = str(call.get("index", 0))
                    entry = pending_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    entry["id"] = entry["id"] or call.get("id", f"call-{turn_id}-{index}")
                    function = call.get("function", {})
                    entry["name"] += function.get("name", "")
                    entry["arguments"] += function.get("arguments", "")
            elif event_type == "response.output_item.added":
                item = data.get("item", {})
                if item.get("type") == "function_call":
                    pending_calls[item.get("id", str(len(pending_calls)))] = {
                        "id": item.get("call_id", item.get("id", "")),
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", ""),
                    }
            elif event_type == "response.function_call_arguments.done":
                item_id = data.get("item_id", str(len(pending_calls)))
                entry = pending_calls.setdefault(item_id, {"id": item_id, "name": "", "arguments": ""})
                entry["arguments"] = data.get("arguments", entry["arguments"])
            elif event_type in {"response.completed", "response.done", "message.completed"}:
                break
        for entry in pending_calls.values():
            if entry.get("name"):
                await self._events.put(
                    ToolCallRequest(
                        entry.get("id", f"call-{turn_id}"),
                        entry["name"],
                        _json_arguments(entry.get("arguments", {})),
                        turn_id,
                    )
                )
        await self._events.put(TurnFinished(turn_id))

    async def events(self):
        while not self._closed:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        self._closed = True
        await self.cancel_turn()
        if self._owns_client:
            await self._client.aclose()
        await self._events.put(None)


def _tool_schema(tool: ToolDefinition) -> dict:
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": dict(tool.parameters),
    }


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


def _json_arguments(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _response_text(body: dict) -> str:
    parts = []
    for item in body.get("output", []) or []:
        if item.get("type") != "message":
            continue
        for part in item.get("content", []) or []:
            if part.get("type") == "output_text":
                parts.append(part.get("text", ""))
    return "".join(parts)
