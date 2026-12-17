"""Adapter for ordinary request/response multimodal APIs."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from .body import Observation, ToolDefinition, ToolResult
from .inference import InferenceEvent, SessionError, TextDelta, ToolCallRequest, TurnFinished


@dataclass(frozen=True, slots=True)
class APIRequest:
    task: str
    messages: tuple[str, ...]
    observation: Observation | None
    tools: tuple[ToolDefinition, ...]


@dataclass(frozen=True, slots=True)
class APIResponse:
    text: str = ""
    tool_calls: tuple[ToolCallRequest, ...] = ()


APIClient = Callable[[APIRequest], APIResponse | Awaitable[APIResponse]]


class StandardAPIAdapter:
    """Turns one-shot API calls into the same event stream as a live session.

    The adapter only requests on user messages by default. Set
    ``request_on_observation=True`` for APIs that should re-plan on each
    observation. It intentionally keeps the policy small; throttling belongs
    to the caller or the API client.
    """

    def __init__(self, client: APIClient, *, request_on_observation: bool = False):
        self.client = client
        self.request_on_observation = request_on_observation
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

    async def push_user_message(self, message: str) -> None:
        self._messages.append(message)
        self._schedule_request()

    async def cancel_turn(self) -> None:
        if self._request_task and not self._request_task.done():
            self._request_task.cancel()
            await asyncio.gather(self._request_task, return_exceptions=True)
        self._request_task = None

    def _schedule_request(self) -> None:
        if self._closed:
            return
        if self._request_task and not self._request_task.done():
            self._request_task.cancel()
        self._request_task = asyncio.create_task(self._request())

    async def _request(self) -> None:
        self._turn_id += 1
        turn_id = self._turn_id
        request = APIRequest(
            task=self._task,
            messages=tuple(self._messages),
            observation=self._latest_observation,
            tools=self._tools,
        )
        try:
            response = self.client(request)
            if inspect.isawaitable(response):
                response = await response
            if response.text:
                await self._events.put(TextDelta(response.text, turn_id))
            for call in response.tool_calls:
                await self._events.put(
                    ToolCallRequest(call.call_id, call.name, call.arguments, turn_id)
                )
            await self._events.put(TurnFinished(turn_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._events.put(SessionError(str(exc), turn_id))

    async def events(self):
        while not self._closed:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        self._closed = True
        await self.cancel_turn()
        await self._events.put(None)


class FakeInferenceSession:
    """Offline streaming session for the desktop demo."""

    def __init__(self):
        self._events: asyncio.Queue[InferenceEvent | None] = asyncio.Queue()
        self._turn_id = 0
        self._closed = False
        self.observations: list[Observation] = []
        self.tool_results: list[ToolResult] = []
        self.messages: list[str] = []
        self.task = ""

    async def start(self, task: str, tools: Sequence[ToolDefinition]) -> None:
        self.task = task
        await self._events.put(TextDelta(f"任务已开始：{task}", 0))

    async def push_observation(self, observation: Observation) -> None:
        self.observations.append(observation)

    async def push_tool_result(self, result: ToolResult) -> None:
        self.tool_results.append(result)
        await self._events.put(TextDelta(f"工具结果：{result.output}", self._turn_id))

    async def push_user_message(self, message: str) -> None:
        self.messages.append(message)
        self._turn_id += 1
        await self._events.put(TextDelta(f"收到插话：{message}", self._turn_id))
        lowered = message.lower()
        if "左" in message or "left" in lowered:
            direction = "left"
        else:
            direction = "right"
        await self._events.put(
            ToolCallRequest(
                call_id=f"fake-{self._turn_id}",
                name="move",
                arguments={"direction": direction, "duration": 0.25},
                turn_id=self._turn_id,
            )
        )
        await self._events.put(TurnFinished(self._turn_id))

    async def cancel_turn(self) -> None:
        self._turn_id += 1

    async def events(self):
        while not self._closed:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        self._closed = True
        await self._events.put(None)
