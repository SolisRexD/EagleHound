"""Agent orchestration and a thread-safe bridge for the Tkinter UI."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .body import Body, Observation, ToolResult
from .inference import (
    InferenceEvent,
    InferenceSession,
    SessionError,
    TextDelta,
    ToolCallRequest,
    TurnFinished,
)


@dataclass(frozen=True, slots=True)
class AgentEvent:
    kind: str
    message: str
    turn_id: int | None = None
    data: Mapping[str, Any] = field(default_factory=dict)


EventHandler = Callable[[AgentEvent], None]


class Agent:
    """Small event-driven Agent independent of a particular inference vendor."""

    def __init__(
        self,
        session: InferenceSession,
        body: Body,
        on_event: EventHandler | None = None,
        *,
        commit_on_observation: bool = False,
    ):
        self.session = session
        self.body = body
        self.on_event = on_event
        self.commit_on_observation = commit_on_observation
        self._event_task: asyncio.Task[None] | None = None
        self._tool_tasks: set[asyncio.Task[None]] = set()
        self._generation = 0
        self._active_turn: int | None = None
        self._last_seen_turn = -1
        self._cancelled_through_turn = -1
        self._started = False

    async def start(self, task: str) -> None:
        await self.session.start(task, self.body.tools())
        self._event_task = asyncio.create_task(self._consume_events())
        self._started = True
        self._emit("status", "Agent 已启动")

    async def observe(self, observation: Observation | None = None) -> Observation:
        if observation is None:
            observation = await self.body.observe()
        await self.session.push_observation(observation)
        if self.commit_on_observation:
            await self.session.commit_observation()
        self._emit(
            "observation",
            observation.description or f"frame {observation.frame_id}",
            data={"observation": observation},
        )
        return observation

    async def send_user_message(self, message: str) -> None:
        if not message.strip():
            return
        self._generation += 1
        await self._cancel_active_work()
        self._emit("user", message)
        await self.session.push_user_message(message.strip())

    async def cancel_current_action(self) -> None:
        self._generation += 1
        await self._cancel_active_work()
        self._emit("cancelled", "当前动作已取消")

    async def close(self) -> None:
        await self.cancel_current_action()
        if self._event_task:
            self._event_task.cancel()
            await asyncio.gather(self._event_task, return_exceptions=True)
        await self.session.close()
        self._started = False

    async def _cancel_inference_only(self) -> None:
        await self.session.cancel_turn()
        self._active_turn = None

    async def _cancel_active_work(self) -> None:
        await self.body.cancel_current_action()
        tasks = tuple(self._tool_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.session.cancel_turn()
        self._cancelled_through_turn = max(self._cancelled_through_turn, self._last_seen_turn)
        self._active_turn = None

    async def _consume_events(self) -> None:
        try:
            async for event in self.session.events():
                await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._emit("error", str(exc))

    async def _handle_event(self, event: InferenceEvent) -> None:
        if isinstance(event, TextDelta):
            self._last_seen_turn = max(self._last_seen_turn, event.turn_id)
            self._active_turn = event.turn_id
            self._emit("text", event.text, event.turn_id)
            return
        if isinstance(event, TurnFinished):
            self._last_seen_turn = max(self._last_seen_turn, event.turn_id)
            self._emit("turn_finished", event.reason, event.turn_id, event.vision)
            return
        if isinstance(event, SessionError):
            if event.turn_id is not None:
                self._last_seen_turn = max(self._last_seen_turn, event.turn_id)
            self._emit("error", event.message, event.turn_id)
            return
        if isinstance(event, ToolCallRequest):
            self._last_seen_turn = max(self._last_seen_turn, event.turn_id)
            if event.turn_id <= self._cancelled_through_turn or (
                self._active_turn is not None and event.turn_id != self._active_turn
            ):
                self._emit(
                    "stale_discarded",
                    f"丢弃过期工具调用：{event.name}",
                    event.turn_id,
                    {"call_id": event.call_id, "name": event.name},
                )
                return
            task = asyncio.create_task(self._execute_tool(event, self._generation))
            self._tool_tasks.add(task)
            task.add_done_callback(self._tool_tasks.discard)

    async def _execute_tool(self, request: ToolCallRequest, generation: int) -> None:
        self._emit("tool_started", request.name, request.turn_id, {"arguments": request.arguments})
        try:
            result = await self.body.call_tool(request.call_id, request.name, request.arguments)
        except asyncio.CancelledError:
            self._emit("cancelled", f"工具已取消：{request.name}", request.turn_id)
            return
        except Exception as exc:  # noqa: BLE001
            result = ToolResult(request.call_id, request.name, str(exc), success=False)
        if generation != self._generation:
            self._emit("stale_discarded", f"丢弃过期工具结果：{request.name}", request.turn_id)
            return
        self._emit(
            "tool_finished",
            result.output,
            request.turn_id,
            {"success": result.success, "cancelled": result.cancelled},
        )
        await self.session.push_tool_result(result)

    def _emit(
        self,
        kind: str,
        message: str,
        turn_id: int | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        if self.on_event:
            self.on_event(AgentEvent(kind, message, turn_id, data or {}))


class AgentController:
    """Runs Agent on a private asyncio thread so Tkinter stays responsive."""

    def __init__(self, agent: Agent):
        self.agent = agent
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="eaglehound-agent", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def submit(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    def start(self, task: str):
        return self.submit(self.agent.start(task))

    def observe(self):
        return self.submit(self.agent.observe())

    def send_user_message(self, message: str):
        return self.submit(self.agent.send_user_message(message))

    def cancel_current_action(self):
        return self.submit(self.agent.cancel_current_action())

    def close(self) -> None:
        future = self.submit(self.agent.close())
        future.result(timeout=5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()
