"""Small protocol surface between the Agent and an inference backend."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .body import Observation, ToolDefinition, ToolResult


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str
    turn_id: int


@dataclass(frozen=True, slots=True)
class ToolCallRequest:
    call_id: str
    name: str
    arguments: Mapping[str, Any]
    turn_id: int


@dataclass(frozen=True, slots=True)
class TurnFinished:
    turn_id: int
    reason: str = "completed"
    vision: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionError:
    message: str
    turn_id: int | None = None


InferenceEvent = TextDelta | ToolCallRequest | TurnFinished | SessionError


class InferenceSession(Protocol):
    """A persistent or request-backed inference conversation."""

    async def start(self, task: str, tools: Sequence[ToolDefinition]) -> None: ...

    async def push_observation(self, observation: Observation) -> None: ...

    async def commit_observation(self) -> None: ...

    async def push_tool_result(self, result: ToolResult) -> None: ...

    async def push_user_message(self, message: str) -> None: ...

    async def cancel_turn(self) -> None: ...

    def events(self) -> AsyncIterator[InferenceEvent]: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class EventLog:
    """Optional helper for adapters that want a simple in-memory trace."""

    items: list[InferenceEvent] = field(default_factory=list)
