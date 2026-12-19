"""A small streaming-capable agent runtime and offline desktop demo."""

from .adapters import APIRequest, APIResponse, StandardAPIAdapter
from .body import Body, FakeBody, Observation, ToolDefinition, ToolResult
from .game_body import (
    DEFAULT_DESKTOP_KEYS,
    DEFAULT_HOLLOW_KNIGHT_KEYS,
    GameBody,
    HollowKnightBody,
    InputDriver,
    KeyMap,
    ScreenCapturer,
    WindowsInputDriver,
    WindowsScreenCapturer,
)
from .http import HTTPInferenceSession
from .inference import (
    InferenceEvent,
    InferenceSession,
    SessionError,
    TextDelta,
    ToolCallRequest,
    TurnFinished,
)
from .runtime import Agent, AgentEvent
from .websocket import WebSocketInferenceSession

__all__ = [
    "DEFAULT_DESKTOP_KEYS",
    "DEFAULT_HOLLOW_KNIGHT_KEYS",
    "APIRequest",
    "APIResponse",
    "Agent",
    "AgentEvent",
    "Body",
    "FakeBody",
    "GameBody",
    "HTTPInferenceSession",
    "HollowKnightBody",
    "InferenceEvent",
    "InferenceSession",
    "InputDriver",
    "KeyMap",
    "Observation",
    "ScreenCapturer",
    "SessionError",
    "StandardAPIAdapter",
    "TextDelta",
    "ToolCallRequest",
    "ToolDefinition",
    "ToolResult",
    "TurnFinished",
    "WebSocketInferenceSession",
    "WindowsInputDriver",
    "WindowsScreenCapturer",
]
