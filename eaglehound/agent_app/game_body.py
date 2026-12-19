"""Desktop game Body adapters with a small, testable input boundary."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import struct
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

from .body import Observation, ToolDefinition, ToolResult


class ScreenCapturer(Protocol):
    def capture(self) -> bytes: ...


class InputDriver(Protocol):
    def key_down(self, key: str) -> None: ...
    def key_up(self, key: str) -> None: ...
    def mouse_move(self, x: int, y: int) -> None: ...
    def mouse_click(self, button: str = "left") -> None: ...
    def release_all(self) -> None: ...


@dataclass(frozen=True, slots=True)
class KeyMap:
    """Maps stable logical names to physical key names."""

    keys: Mapping[str, str]

    def resolve(self, logical_key: str) -> str:
        try:
            return self.keys[logical_key]
        except KeyError as exc:
            available = ", ".join(sorted(self.keys))
            raise ValueError(f"unknown logical key {logical_key!r}; available: {available}") from exc

    @classmethod
    def from_json(cls, path: str | os.PathLike[str]) -> KeyMap:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in payload.items()
        ):
            raise ValueError("keymap JSON must be an object of string names")
        return cls(dict(payload))


DEFAULT_HOLLOW_KNIGHT_KEYS = {
    "left": "a",
    "right": "d",
    "up": "w",
    "down": "s",
    "jump": "space",
    "attack": "j",
    "dash": "k",
    "focus": "q",
    "interact": "e",
    "map": "tab",
    "pause": "esc",
}


DEFAULT_DESKTOP_KEYS = {
    "left": "left",
    "right": "right",
    "up": "up",
    "down": "down",
    "a": "a",
    "d": "d",
    "w": "w",
    "s": "s",
    "space": "space",
    "enter": "enter",
    "esc": "esc",
    "tab": "tab",
    "shift": "shift",
    "ctrl": "ctrl",
    "alt": "alt",
    **{str(digit): str(digit) for digit in range(10)},
}


class GameBody:
    """Generic keyboard/mouse game Body with bounded actions and cancellation."""

    def __init__(
        self,
        capturer: ScreenCapturer,
        input_driver: InputDriver,
        *,
        keymap: KeyMap | Mapping[str, str],
        name: str = "desktop-game",
        max_duration: float = 10.0,
    ):
        self.capturer = capturer
        self.input_driver = input_driver
        self.keymap = keymap if isinstance(keymap, KeyMap) else KeyMap(dict(keymap))
        self.name = name
        self.max_duration = max(0.0, float(max_duration))
        self.frame_id = 0
        self.current_action: str | None = None
        self._cancel_event = asyncio.Event()
        self._held_physical: set[str] = set()
        self._action_lock = asyncio.Lock()

    def tools(self) -> Sequence[ToolDefinition]:
        return (
            ToolDefinition(
                name="press_key",
                description="Press one configured logical game key, optionally holding it briefly.",
                parameters={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "enum": sorted(self.keymap.keys)},
                        "duration": {"type": "number", "minimum": 0, "maximum": self.max_duration},
                    },
                    "required": ["key"],
                },
            ),
            ToolDefinition(
                name="hold_keys",
                description="Hold several configured logical keys together for a bounded duration.",
                parameters={
                    "type": "object",
                    "properties": {
                        "keys": {"type": "array", "items": {"type": "string"}},
                        "duration": {"type": "number", "minimum": 0, "maximum": self.max_duration},
                    },
                    "required": ["keys", "duration"],
                },
            ),
            ToolDefinition(
                name="mouse_move",
                description="Move the mouse cursor to screen coordinates.",
                parameters={
                    "type": "object",
                    "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
                    "required": ["x", "y"],
                },
            ),
            ToolDefinition(
                name="mouse_click",
                description="Click the mouse with the selected button.",
                parameters={
                    "type": "object",
                    "properties": {"button": {"type": "string", "enum": ["left", "right", "middle"]}},
                },
            ),
            ToolDefinition(
                name="run_action_sequence",
                description="Run a finite sequence of configured key actions in order.",
                parameters={
                    "type": "object",
                    "properties": {
                        "actions": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 32,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "tool": {"type": "string", "enum": ["press_key", "hold_keys"]},
                                    "arguments": {"type": "object"},
                                },
                                "required": ["tool", "arguments"],
                            },
                        }
                    },
                    "required": ["actions"],
                },
            ),
            ToolDefinition(
                name="release_all",
                description="Release every key currently held by this Body.",
                parameters={"type": "object", "properties": {}},
            ),
        )

    async def observe(self) -> Observation:
        self.frame_id += 1
        image = await asyncio.to_thread(self.capturer.capture)
        return Observation(
            frame_id=self.frame_id,
            image=image,
            description=f"{self.name} frame {self.frame_id}",
            metadata={
                "body": self.name,
                "action": self.current_action,
                "held_keys": sorted(self._held_physical),
            },
        )

    async def call_tool(self, call_id: str, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        if name == "run_action_sequence":
            return await self._run_action_sequence(call_id, arguments)
        if name == "release_all":
            await self.cancel_current_action()
            return ToolResult(call_id, name, "released all inputs", cancelled=True)
        if name == "mouse_move":
            try:
                x, y = int(arguments["x"]), int(arguments["y"])
            except (KeyError, TypeError, ValueError):
                return ToolResult(call_id, name, "x and y must be integers", success=False)
            await asyncio.to_thread(self.input_driver.mouse_move, x, y)
            return ToolResult(call_id, name, f"moved mouse to ({x}, {y})")
        if name == "mouse_click":
            button = str(arguments.get("button", "left"))
            if button not in {"left", "right", "middle"}:
                return ToolResult(call_id, name, "button must be left, right, or middle", success=False)
            await asyncio.to_thread(self.input_driver.mouse_click, button)
            return ToolResult(call_id, name, f"clicked {button}")
        if name not in {"press_key", "hold_keys"}:
            return ToolResult(call_id, name, f"unknown tool: {name}", success=False)
        if self._action_lock.locked():
            return ToolResult(call_id, name, "another action is already running", success=False)
        async with self._action_lock:
            self._cancel_event.clear()
            self.current_action = name
            try:
                return await self._execute_key_action(call_id, name, arguments)
            finally:
                self.current_action = None

    async def _run_action_sequence(
        self, call_id: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        raw_actions = arguments.get("actions")
        if not isinstance(raw_actions, Sequence) or isinstance(raw_actions, (str, bytes)):
            return ToolResult(call_id, "run_action_sequence", "actions must be a list", success=False)
        if not raw_actions or len(raw_actions) > 32:
            return ToolResult(
                call_id,
                "run_action_sequence",
                "actions must contain between 1 and 32 items",
                success=False,
            )
        if self._action_lock.locked():
            return ToolResult(
                call_id,
                "run_action_sequence",
                "another action is already running",
                success=False,
            )
        async with self._action_lock:
            self._cancel_event.clear()
            self.current_action = f"run_action_sequence ({len(raw_actions)} steps)"
            try:
                for index, step in enumerate(raw_actions):
                    if not isinstance(step, Mapping):
                        return ToolResult(
                            call_id, "run_action_sequence", f"step {index} must be an object", success=False
                        )
                    step_name = step.get("tool")
                    step_arguments = step.get("arguments")
                    if step_name not in {"press_key", "hold_keys"}:
                        return ToolResult(
                            call_id, "run_action_sequence", f"step {index} has unsupported tool", success=False
                        )
                    if not isinstance(step_arguments, Mapping):
                        return ToolResult(
                            call_id, "run_action_sequence", f"step {index} arguments must be an object", success=False
                        )
                    result = await self._execute_key_action(
                        f"{call_id}:{index}", step_name, step_arguments
                    )
                    if not result.success:
                        return ToolResult(
                            call_id,
                            "run_action_sequence",
                            f"step {index} failed: {result.output or result.error}",
                            success=False,
                            cancelled=result.cancelled,
                        )
                return ToolResult(
                    call_id, "run_action_sequence", f"completed {len(raw_actions)} actions"
                )
            finally:
                self.current_action = None

    async def _execute_key_action(
        self, call_id: str, name: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        if name == "press_key":
            logical_keys = [str(arguments.get("key", ""))]
        else:
            raw_keys = arguments.get("keys", ())
            if not isinstance(raw_keys, Sequence) or isinstance(raw_keys, (str, bytes)):
                return ToolResult(call_id, name, "keys must be a list", success=False)
            logical_keys = [str(key) for key in raw_keys]
        try:
            physical_keys = [self.keymap.resolve(key) for key in logical_keys]
            duration = min(max(float(arguments.get("duration", 0.0)), 0.0), self.max_duration)
        except (TypeError, ValueError) as exc:
            return ToolResult(call_id, name, str(exc), success=False)
        if not physical_keys or any(not key for key in physical_keys):
            return ToolResult(call_id, name, "at least one key is required", success=False)
        try:
            for key in physical_keys:
                await asyncio.to_thread(self.input_driver.key_down, key)
                self._held_physical.add(key)
            deadline = asyncio.get_running_loop().time() + duration
            while asyncio.get_running_loop().time() < deadline:
                if self._cancel_event.is_set():
                    return ToolResult(call_id, name, "action cancelled", success=False, cancelled=True)
                await asyncio.sleep(min(0.05, deadline - asyncio.get_running_loop().time()))
            return ToolResult(call_id, name, f"completed {','.join(logical_keys)}")
        finally:
            for key in reversed(physical_keys):
                await asyncio.to_thread(self.input_driver.key_up, key)
                self._held_physical.discard(key)

    async def cancel_current_action(self) -> None:
        self._cancel_event.set()
        await asyncio.to_thread(self.input_driver.release_all)
        self._held_physical.clear()
        self.current_action = None

    async def close(self) -> None:
        await self.cancel_current_action()


class HollowKnightBody(GameBody):
    """Hollow Knight defaults; pass a custom KeyMap for remapped controls."""

    def __init__(
        self,
        capturer: ScreenCapturer,
        input_driver: InputDriver,
        *,
        keymap: KeyMap | Mapping[str, str] | None = None,
        max_duration: float = 10.0,
    ):
        super().__init__(
            capturer,
            input_driver,
            keymap=keymap or DEFAULT_HOLLOW_KNIGHT_KEYS,
            name="hollow-knight",
            max_duration=max_duration,
        )


class WindowsInputDriver:
    """Minimal Win32 SendInput keyboard/mouse driver."""

    _KEYS: ClassVar[dict[str, int]] = {
        **{str(code): 0x30 + code for code in range(10)},
        **{chr(code + 0x41): code + 0x41 for code in range(26)},
        "space": 0x20,
        "tab": 0x09,
        "esc": 0x1B,
        "enter": 0x0D,
        "shift": 0x10,
        "ctrl": 0x11,
        "alt": 0x12,
        "left": 0x25,
        "up": 0x26,
        "right": 0x27,
        "down": 0x28,
    }

    def __init__(self):
        if os.name != "nt":
            raise OSError("WindowsInputDriver requires Windows")
        self._user32 = ctypes.windll.user32
        self._held: set[str] = set()

    def _vk(self, key: str) -> int:
        normalized = key.lower()
        if normalized in self._KEYS:
            return self._KEYS[normalized]
        if len(key) == 1:
            return ord(key.upper())
        raise ValueError(f"unsupported Windows key: {key}")

    def _send_key(self, key: str, flags: int) -> None:
        vk = self._vk(key)
        event = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags))
        if self._user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) != 1:
            raise ctypes.WinError()

    def key_down(self, key: str) -> None:
        self._send_key(key, 0)
        self._held.add(key)

    def key_up(self, key: str) -> None:
        self._send_key(key, KEYEVENTF_KEYUP)
        self._held.discard(key)

    def mouse_move(self, x: int, y: int) -> None:
        if not self._user32.SetCursorPos(int(x), int(y)):
            raise ctypes.WinError()

    def mouse_click(self, button: str = "left") -> None:
        flags = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }
        try:
            down, up = flags[button]
        except KeyError as exc:
            raise ValueError(f"unsupported mouse button: {button}") from exc
        for flag in (down, up):
            event = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=flag))
            if self._user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) != 1:
                raise ctypes.WinError()

    def release_all(self) -> None:
        for key in tuple(self._held):
            try:
                self.key_up(key)
            except OSError:
                self._held.discard(key)


_DPI_AWARENESS_INITIALIZED = False


def enable_windows_dpi_awareness() -> None:
    """Opt into Per-Monitor V2 DPI awareness so GetSystemMetrics matches physical pixels."""
    global _DPI_AWARENESS_INITIALIZED
    if _DPI_AWARENESS_INITIALIZED or os.name != "nt":
        return
    _DPI_AWARENESS_INITIALIZED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


class WindowsScreenCapturer:
    """Capture a window or the full desktop as PNG (or BMP/RGB) bytes."""

    def __init__(
        self,
        window_title: str | None = None,
        *,
        image_format: str = "png",
        max_side: int = 768,
    ):
        if os.name != "nt":
            raise OSError("WindowsScreenCapturer requires Windows")
        if image_format not in {"png", "bmp", "rgb"}:
            raise ValueError("image_format must be 'png', 'bmp', or 'rgb'")
        enable_windows_dpi_awareness()
        self.window_title = window_title
        self.image_format = image_format
        self.max_side = max(0, int(max_side))
        self.width = 0
        self.height = 0
        self._user32 = ctypes.windll.user32
        self._gdi32 = ctypes.windll.gdi32

    def capture(self) -> bytes:
        hwnd = _find_window(self._user32, self.window_title) if self.window_title else 0
        if self.window_title and not hwnd:
            raise RuntimeError(f"window not found: {self.window_title}")
        if hwnd:
            rect = RECT()
            if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                raise ctypes.WinError()
            left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        else:
            left, top = 0, 0
            right = self._user32.GetSystemMetrics(0)
            bottom = self._user32.GetSystemMetrics(1)
        width, height = right - left, bottom - top
        target_width, target_height = width, height
        if self.max_side and max(width, height) > self.max_side:
            scale = self.max_side / max(width, height)
            target_width = max(1, round(width * scale))
            target_height = max(1, round(height * scale))
        width, height, pixels = _capture_pixels(
            self._user32,
            self._gdi32,
            left,
            top,
            width,
            height,
            target_width=target_width,
            target_height=target_height,
        )
        self.width, self.height = width, height
        if self.image_format == "rgb":
            rgb = bytearray(width * height * 3)
            rgb[0::3] = pixels[2::4]
            rgb[1::3] = pixels[1::4]
            rgb[2::3] = pixels[0::4]
            return bytes(rgb)
        if self.image_format == "bmp":
            return _encode_bmp(width, height, pixels)
        return _encode_png(width, height, pixels)


def _find_window(user32, title: str) -> int:
    hwnd = user32.FindWindowW(None, title)
    if hwnd:
        return hwnd
    needle = title.casefold()
    matches: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def visit(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if needle in buffer.value.casefold():
                    matches.append(hwnd)
                    return False
        return True

    user32.EnumWindows(enum_proc(visit), 0)
    return matches[0] if matches else 0


def _capture_pixels(
    user32,
    gdi32,
    left: int,
    top: int,
    width: int,
    height: int,
    *,
    target_width: int | None = None,
    target_height: int | None = None,
):
    if width <= 0 or height <= 0:
        raise ValueError("capture region must have positive dimensions")
    target_width = target_width or width
    target_height = target_height or height
    desktop = user32.GetDesktopWindow()
    source_dc = user32.GetWindowDC(desktop)
    memory_dc = gdi32.CreateCompatibleDC(source_dc)
    bitmap = gdi32.CreateCompatibleBitmap(source_dc, target_width, target_height)
    old_bitmap = gdi32.SelectObject(memory_dc, bitmap)
    try:
        if (target_width, target_height) == (width, height):
            if not gdi32.BitBlt(memory_dc, 0, 0, width, height, source_dc, left, top, SRCCOPY):
                raise ctypes.WinError()
        else:
            gdi32.SetStretchBltMode(memory_dc, HALFTONE)
            gdi32.SetBrushOrgEx(memory_dc, 0, 0, None)
            if not gdi32.StretchBlt(
                memory_dc,
                0,
                0,
                target_width,
                target_height,
                source_dc,
                left,
                top,
                width,
                height,
                SRCCOPY,
            ):
                raise ctypes.WinError()
        header = BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth = target_width
        header.biHeight = -target_height
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = BI_RGB
        pixels = (ctypes.c_ubyte * (target_width * target_height * 4))()
        if not gdi32.GetDIBits(
            memory_dc, bitmap, 0, target_height, pixels, ctypes.byref(header), DIB_RGB_COLORS
        ):
            raise ctypes.WinError()
        return target_width, target_height, bytes(pixels)
    finally:
        gdi32.SelectObject(memory_dc, old_bitmap)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(desktop, source_dc)


def _encode_bmp(width: int, height: int, pixels: bytes) -> bytes:
    offset = 14 + 40
    size = offset + len(pixels)
    file_header = struct.pack("<2sIHHI", b"BM", size, 0, 0, offset)
    info_header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    return file_header + info_header + pixels


def _encode_png(width: int, height: int, pixels: bytes) -> bytes:
    stride = width * 4
    raw = bytearray()
    for offset in range(0, len(pixels), stride):
        row = bytearray(pixels[offset : offset + stride])
        row[0::4], row[2::4] = row[2::4], row[0::4]
        row[3::4] = b"\xff" * width
        raw.append(0)
        raw.extend(row)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 1))
        + chunk(b"IEND", b"")
    )


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", ctypes.c_uint32), ("data", INPUT_UNION)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
SRCCOPY = 0x00CC0020
HALFTONE = 4
BI_RGB = 0
DIB_RGB_COLORS = 0
