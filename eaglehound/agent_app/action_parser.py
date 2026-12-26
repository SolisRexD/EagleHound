"""Incremental, side-effect-free parser for compact RIL actions."""

from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RILAction:
    """One complete action or a streaming text fragment."""

    name: str
    arguments: dict[str, object]
    raw: str
    final: bool = True


class RILStreamParser:
    """Parse ``«op!args»`` actions across arbitrary text-delta boundaries.

    The parser never executes input. It returns structured events for a caller
    to route to a shadow sink or a real input adapter after explicit arming.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._type_emitted = 0

    def feed(self, delta: str) -> list[RILAction]:
        self._buffer += delta
        events: list[RILAction] = []
        while True:
            start = self._buffer.find("«")
            if start < 0:
                self._buffer = self._buffer[-1:]
                break
            if start:
                self._buffer = self._buffer[start:]
            end = self._buffer.find("»", 1)
            body = self._buffer[1:]
            if body.startswith('type!"') and end < 0:
                events.extend(self._stream_type(body))
                break
            if end < 0:
                break
            body = self._buffer[1:end]
            events.extend(self._parse_complete(body))
            self._buffer = self._buffer[end + 1 :]
            self._type_emitted = 0
        return events

    def flush(self) -> list[RILAction]:
        """Discard incomplete markup at turn end."""

        self._buffer = ""
        self._type_emitted = 0
        return []

    def _stream_type(self, body: str) -> list[RILAction]:
        raw = body[len('type!"') :]
        raw = raw.removesuffix('"')
        try:
            text = json.loads('"' + raw + '"')
        except json.JSONDecodeError:
            return []
        if len(text) <= self._type_emitted:
            return []
        fragment = text[self._type_emitted :]
        self._type_emitted = len(text)
        return [RILAction("type_text_delta", {"text": fragment, "final": False}, body, False)]

    def _parse_complete(self, body: str) -> list[RILAction]:
        if body == "wait!" or body == "wait":
            return [RILAction("wait", {}, body)]
        if "!" not in body:
            return []
        op, value = body.split("!", 1)
        op = op.strip().lower()
        value = value.strip()
        if op in {"click", "rclick"}:
            parts = [part.strip() for part in value.split(",")]
            if len(parts) != 2:
                return []
            try:
                x, y = (float(parts[0]), float(parts[1]))
            except ValueError:
                return []
            if not 0 <= x <= 1 or not 0 <= y <= 1:
                return []
            return [RILAction("mouse_click", {"x": x, "y": y, "button": "right" if op == "rclick" else "left"}, body)]
        if op == "scroll":
            try:
                dy = int(value)
            except ValueError:
                return []
            return [RILAction("scroll", {"dy": dy}, body)]
        if op == "key" and value:
            return [RILAction("press_key", {"key": value.lower()}, body)]
        if op == "type" and value.startswith('"'):
            try:
                text = json.loads(value)
            except json.JSONDecodeError:
                return []
            events: list[RILAction] = []
            if len(text) > self._type_emitted:
                fragment = text[self._type_emitted :]
                events.append(RILAction("type_text_delta", {"text": fragment, "final": False}, body, False))
            events.append(
                RILAction(
                    "type_text_delta",
                    {"text": "", "final": True, "length": len(text)},
                    body,
                    True,
                )
            )
            return events
        return []
