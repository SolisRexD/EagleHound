"""Observation-only Body and frame capturers for passive video understanding."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from .body import Observation, ToolDefinition, ToolResult
from .game_body import ScreenCapturer


class ObserverBody:
    """Passive Body that only watches frames; it exposes no tools."""

    def __init__(self, capturer: ScreenCapturer, *, name: str = "observer"):
        self.capturer = capturer
        self.name = name
        self.frame_id = 0

    def tools(self) -> Sequence[ToolDefinition]:
        return ()

    async def observe(self) -> Observation:
        self.frame_id += 1
        data = await asyncio.to_thread(self.capturer.capture)
        width = int(getattr(self.capturer, "width", 0) or 0)
        height = int(getattr(self.capturer, "height", 0) or 0)
        description = f"{self.name} frame {self.frame_id}"
        if width > 0 and height > 0 and len(data) == width * height * 3:
            return Observation(
                frame_id=self.frame_id,
                rgb=data,
                width=width,
                height=height,
                description=description,
            )
        return Observation(frame_id=self.frame_id, image=data, description=description)

    async def call_tool(
        self, call_id: str, name: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        return ToolResult(call_id, name, f"observer has no tools: {name}", success=False)

    async def cancel_current_action(self) -> None:
        return None


class VideoCapturer:
    """Decode a video file to raw RGB24 frames through an ffmpeg subprocess."""

    def __init__(
        self,
        path: str | Path,
        *,
        width: int = 512,
        height: int = 288,
        loop: bool = True,
        ffmpeg_path: str | Path = r"D:\ffmpeg\bin\ffmpeg.exe",
        spawn: Callable[..., Any] = subprocess.Popen,
    ):
        self.path = str(path)
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.loop = loop
        self.ffmpeg_path = str(ffmpeg_path)
        if not Path(self.ffmpeg_path).is_file():
            raise FileNotFoundError(
                f"ffmpeg not found at {self.ffmpeg_path}; install ffmpeg or pass ffmpeg_path"
            )
        self._spawn = spawn
        self._process: Any | None = None
        self._frame_bytes = self.width * self.height * 3

    def _command(self) -> list[str]:
        return [
            self.ffmpeg_path,
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            self.path,
            "-vf",
            f"scale={self.width}:{self.height}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ]

    def _start(self) -> None:
        self._process = self._spawn(
            self._command(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )

    def _read_frame(self) -> bytes | None:
        data = self._process.stdout.read(self._frame_bytes)
        if data is None or len(data) < self._frame_bytes:
            return None
        return data

    def capture(self) -> bytes:
        if self._process is None:
            self._start()
        frame = self._read_frame()
        if frame is None and self.loop:
            self.close()
            self._start()
            frame = self._read_frame()
        if frame is None:
            self.close()
            raise RuntimeError(f"video stream ended: {self.path}")
        return frame

    def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        with suppress(Exception):
            process.stdout.close()
        with suppress(Exception):
            process.terminate()
        with suppress(Exception):
            process.wait(timeout=2)


class PngSequenceCapturer:
    """Read PNG frames from a directory in sorted order, optionally looping."""

    def __init__(self, directory: str | Path, *, loop: bool = True):
        self.files = sorted(Path(directory).glob("*.png"))
        if not self.files:
            raise FileNotFoundError(f"no PNG frames found in {directory}")
        self.loop = loop
        self._index = 0

    def capture(self) -> bytes:
        if self._index >= len(self.files):
            if not self.loop:
                raise RuntimeError("PNG sequence exhausted")
            self._index = 0
        data = self.files[self._index].read_bytes()
        self._index += 1
        return data
