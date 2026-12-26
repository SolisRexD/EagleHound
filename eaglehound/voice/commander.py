from __future__ import annotations

import math
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .loopback import LoopbackCommandSender, LoopbackResult


class AudioRecognizer(Protocol):
    def transcribe(self, audio_path: Path) -> str: ...


@dataclass(frozen=True)
class VoiceCommand:
    text: str
    audio_path: Path
    recognition_ms: float
    loopback_ms: float


class MockRecognizer:
    """Deterministic recognizer for offline tests and shadow-mode demos."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[Path] = []

    def transcribe(self, audio_path: Path) -> str:
        self.calls.append(Path(audio_path))
        return self.text


class SherpaOnnxRecognizer:
    """Small CPU adapter for a configured sherpa-onnx offline model.

    Imports and model construction are delayed until the first transcription,
    so the core package and its tests stay dependency-free. The exact model
    files are supplied by the caller and are printed by the CLI.
    """

    def __init__(self, model_path: Path, recognizer_factory) -> None:
        self.model_path = Path(model_path)
        self._factory = recognizer_factory
        self._recognizer = None

    def transcribe(self, audio_path: Path) -> str:
        samples, sample_rate = read_wav_mono(Path(audio_path))
        if self._recognizer is None:
            self._recognizer = self._factory(self.model_path)
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        self._recognizer.decode_stream(stream)
        return str(stream.result.text).strip()


def make_sherpa_onnx_recognizer(
    model_path: Path,
    tokens_path: Path,
    *,
    language: str = "zh",
    num_threads: int = 2,
) -> SherpaOnnxRecognizer:
    """Build a SenseVoice-style sherpa-onnx recognizer on demand.

    The optional dependency is imported only when this function is called.
    Model construction errors are surfaced to the manual launcher with the
    configured paths rather than silently falling back to another backend.
    """

    try:
        import sherpa_onnx
    except ImportError as error:
        raise RuntimeError("install sherpa-onnx to enable the optional CPU ASR backend") from error
    offline = getattr(sherpa_onnx, "OfflineRecognizer", None)
    factory = getattr(offline, "from_sense_voice", None)
    if factory is None:
        raise RuntimeError("installed sherpa-onnx lacks OfflineRecognizer.from_sense_voice")

    def create(_path: Path):
        return factory(
            model=str(model_path),
            tokens=str(tokens_path),
            num_threads=num_threads,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            language=language,
        )

    return SherpaOnnxRecognizer(model_path, create)


def read_wav_mono(path: Path) -> tuple[list[float], int]:
    with wave.open(str(path), "rb") as source:
        if source.getnchannels() != 1:
            raise ValueError("voice fixture must be mono PCM WAV")
        if source.getsampwidth() != 2:
            raise ValueError("voice fixture must use 16-bit PCM")
        sample_rate = source.getframerate()
        frames = source.readframes(source.getnframes())
    samples = [int.from_bytes(frames[i : i + 2], "little", signed=True) / 32768.0 for i in range(0, len(frames), 2)]
    return samples, sample_rate


def rms_wav(path: Path) -> float:
    samples, _ = read_wav_mono(path)
    return math.sqrt(sum(sample * sample for sample in samples) / max(1, len(samples)))


class PushToTalkController:
    """A push/release state machine with no OS input side effects.

    A platform adapter may later call ``press`` and ``release``. Tests call
    those methods directly with offline WAV fixtures and MockRecognizer.
    """

    def __init__(
        self,
        recognizer: AudioRecognizer,
        sender: LoopbackCommandSender,
        *,
        min_hold_ms: int = 120,
        min_chars: int = 2,
        min_rms: float = 0.002,
        clock=time.monotonic,
    ) -> None:
        self.recognizer = recognizer
        self.sender = sender
        self.min_hold_ms = min_hold_ms
        self.min_chars = min_chars
        self.min_rms = min_rms
        self.clock = clock
        self._pressed_at: float | None = None

    @property
    def pressed(self) -> bool:
        return self._pressed_at is not None

    def press(self, now: float | None = None) -> None:
        if self._pressed_at is None:
            self._pressed_at = self.clock() if now is None else now

    def release(self, audio_path: str | Path, now: float | None = None) -> VoiceCommand | None:
        if self._pressed_at is None:
            return None
        released_at = self.clock() if now is None else now
        held_ms = max(0.0, (released_at - self._pressed_at) * 1000.0)
        self._pressed_at = None
        path = Path(audio_path)
        if held_ms < self.min_hold_ms or rms_wav(path) < self.min_rms:
            return None
        started = self.clock()
        text = " ".join(self.recognizer.transcribe(path).split())
        recognition_ms = (self.clock() - started) * 1000.0
        if len(text) < self.min_chars:
            return None
        sent: LoopbackResult = self.sender.send(text)
        return VoiceCommand(text, path, recognition_ms, sent.elapsed_ms)
