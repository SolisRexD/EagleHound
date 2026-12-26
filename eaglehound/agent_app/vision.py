"""Negotiated Basalt offer/latch telemetry, scoped to one engine window."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


def negotiate_vision(request: str, ready: Mapping[str, Any]) -> str:
    if request == "off":
        return "off"
    if request not in {"b", "a2"}:
        raise ValueError("vision_mode must be off, b or a2")
    names = ready.get("capabilities", [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError("ready.capabilities must be a string array")
    if "vision_b160" in names:
        raise ValueError("vision_b160 cannot supply 236 rows or A2; switch engine")
    if "vision_b236" in names:
        if request == "a2":
            raise ValueError("A2 requires an engine without a compressor")
        return "b"
    return "a2"


def format_vision(metrics: Mapping[str, Any]) -> str:
    def display(key: str) -> str:
        return "—" if metrics[key] is None else f"{metrics[key]:.2f}"

    label = "A2 (fallback)" if metrics["fallback"] else metrics["fusion"].upper()
    return (
        f"{label} {metrics['vis_tokens']}vt | comp_ms={display('comp_ms')} "
        f"xfer_ms={display('xfer_ms')} | ViT Hz={display('vit_hz')} Dec Hz={display('dec_hz')}"
    )


@dataclass
class VisionWindow:
    requested: str
    fusion: str
    last_pts: float = -1.0
    offers: int = 0
    last_seq: int = 0
    completed: int = 0
    first_completed: int = 0
    first_ack: float | None = None
    first_done: float | None = None
    decisions: int = 0

    def receipt(self, packet: Mapping[str, Any], now: float) -> dict[str, Any]:
        def count(key: str) -> int:
            value = packet.get(key)
            if type(value) is not int or value < 0:
                raise ValueError(f"invalid frame_ok.{key}")
            return value

        def timing(key: str) -> float:
            value = packet.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"invalid frame_ok.{key}")
            return value

        route_b = self.fusion == "b"
        tokens = count("vis_tokens")
        if packet.get("fusion") != self.fusion or tokens != (236 if route_b else 224):
            raise ValueError("frame_ok disagrees with negotiated vision mode")
        if route_b and (
            count("history_rows") != 16
            or count("history_frames") > 1
            or count("packet_bytes") != 236 * 2048 * 2
            or packet.get("transport") not in ("local", "pinned")
        ):
            raise ValueError("invalid 236-row vision packet")
        seq, completed = count("source_seq"), count("completed")
        if seq <= self.last_seq or not self.completed < completed <= seq:
            raise ValueError("stale or invalid vision counters")
        if self.first_ack is None:
            self.first_ack, self.first_completed = now, completed
        self.completed, self.last_seq = completed, seq
        elapsed = now - self.first_ack
        return {
            "fusion": self.fusion,
            "fallback": self.requested != self.fusion,
            "vis_tokens": tokens,
            "source_seq": seq,
            "completed": completed,
            "encode_ms": timing("encode_ms"),
            "comp_ms": timing("compress_ms") if route_b else None,
            "xfer_ms": timing("xfer_ms") if route_b or "xfer_ms" in packet else None,
            "transport": packet.get("transport"),
            "pts_ms": timing("pts_ms") if route_b else None,
            "vit_hz": (completed - self.first_completed) / elapsed if elapsed > 0 else None,
        }

    def decision_hz(self, now: float) -> float | None:
        if self.first_done is None:
            self.first_done = now
        self.decisions += 1
        elapsed = now - self.first_done
        return (self.decisions - 1) / elapsed if elapsed > 0 else None
