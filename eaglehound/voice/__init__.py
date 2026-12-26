"""Offline, loopback-only voice command primitives.

The package deliberately has no microphone or global-hook implementation. A
future interactive front end can feed push/release events into
``PushToTalkController`` after explicit user opt-in.
"""

from .commander import MockRecognizer, PushToTalkController, VoiceCommand
from .loopback import LoopbackCommandSender

__all__ = ["LoopbackCommandSender", "MockRecognizer", "PushToTalkController", "VoiceCommand"]
