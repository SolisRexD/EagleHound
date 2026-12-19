"""Body and tool contracts used by the small Agent runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class Observation:
    frame_id: int
    image: bytes | None = None
    description: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    rgb: bytes | None = None
    width: int = 0
    height: int = 0


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    parameters: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    name: str
    output: str
    success: bool = True
    cancelled: bool = False


class Body(Protocol):
    def tools(self) -> Sequence[ToolDefinition]: ...

    async def observe(self) -> Observation: ...

    async def call_tool(self, call_id: str, name: str, arguments: Mapping[str, Any]) -> ToolResult: ...

    async def cancel_current_action(self) -> None: ...


class FakeBody:
    """Offline body used by the GUI demo and unit tests."""

    _PLACEHOLDER_PNG = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0dIDAT\x08\x99c\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    def __init__(self, action_delay: float = 0.25):
        self.action_delay = action_delay
        self.frame_id = 0
        self.position = 0
        self.current_action: str | None = None
        self._cancel_event = asyncio.Event()

    def tools(self) -> Sequence[ToolDefinition]:
        return (
            ToolDefinition(
                name="move",
                description="Move the demo body left or right for a short duration.",
                parameters={
                    "type": "object",
                    "properties": {
                        "direction": {"type": "string", "enum": ["left", "right"]},
                        "duration": {"type": "number", "minimum": 0, "maximum": 3},
                    },
                    "required": ["direction"],
                },
            ),
            ToolDefinition(
                name="stop",
                description="Stop the current demo action.",
                parameters={"type": "object", "properties": {}},
            ),
        )

    async def observe(self) -> Observation:
        self.frame_id += 1
        return Observation(
            frame_id=self.frame_id,
            image=self._PLACEHOLDER_PNG,
            description=f"fake body frame {self.frame_id}; position={self.position}",
            metadata={"position": self.position, "action": self.current_action},
        )

    async def call_tool(self, call_id: str, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        if name == "stop":
            await self.cancel_current_action()
            return ToolResult(call_id, name, "stopped", success=True, cancelled=True)
        if name != "move":
            return ToolResult(call_id, name, f"unknown tool: {name}", success=False)

        direction = str(arguments.get("direction", "right"))
        if direction not in {"left", "right"}:
            return ToolResult(call_id, name, "direction must be left or right", success=False)
        try:
            duration = min(max(float(arguments.get("duration", self.action_delay)), 0.0), 3.0)
        except (TypeError, ValueError):
            return ToolResult(call_id, name, "duration must be a number", success=False)

        self.current_action = f"move {direction}"
        self._cancel_event.clear()
        try:
            deadline = asyncio.get_running_loop().time() + duration
            while asyncio.get_running_loop().time() < deadline:
                if self._cancel_event.is_set():
                    return ToolResult(call_id, name, "action cancelled", success=False, cancelled=True)
                await asyncio.sleep(min(0.05, max(deadline - asyncio.get_running_loop().time(), 0.0)))
            self.position += 1 if direction == "right" else -1
            return ToolResult(call_id, name, f"moved {direction}; position={self.position}")
        finally:
            self.current_action = None

    async def cancel_current_action(self) -> None:
        self._cancel_event.set()
        self.current_action = None
