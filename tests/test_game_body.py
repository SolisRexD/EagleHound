import asyncio
import json
import struct
import zlib

from eaglehound.agent_app.game_body import (
    DEFAULT_HOLLOW_KNIGHT_KEYS,
    HollowKnightBody,
    KeyMap,
    _encode_png,
)


class FakeCapture:
    def __init__(self):
        self.calls = 0

    def capture(self):
        self.calls += 1
        return b"BMP-frame"


def test_encode_png_produces_valid_rgba_png():
    width, height = 3, 2
    bgra = bytes([10, 20, 30, 0] * (width * height))
    png = _encode_png(width, height, bgra)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    ihdr_len = struct.unpack(">I", png[8:12])[0]
    assert png[12:16] == b"IHDR"
    decoded_width, decoded_height, depth, color = struct.unpack(">IIBB", png[16:26])
    assert (decoded_width, decoded_height, depth, color) == (width, height, 8, 6)
    offset = 8 + 12 + ihdr_len
    idat_len = struct.unpack(">I", png[offset : offset + 4])[0]
    assert png[offset + 4 : offset + 8] == b"IDAT"
    raw = zlib.decompress(png[offset + 8 : offset + 8 + idat_len])
    assert len(raw) == height * (1 + width * 4)
    first_row = raw[1 : 1 + width * 4]
    assert first_row[:4] == bytes([30, 20, 10, 255])


class FakeInput:
    def __init__(self):
        self.events = []

    def key_down(self, key):
        self.events.append(("down", key))

    def key_up(self, key):
        self.events.append(("up", key))

    def mouse_move(self, x, y):
        self.events.append(("move", x, y))

    def mouse_click(self, button="left"):
        self.events.append(("click", button))

    def release_all(self):
        self.events.append(("release_all",))


def test_hollow_knight_body_captures_and_uses_logical_keymap():
    async def scenario():
        capture = FakeCapture()
        inputs = FakeInput()
        body = HollowKnightBody(capture, inputs, keymap={"move_right": "d"}, max_duration=0.2)
        observation = await body.observe()
        result = await body.call_tool("1", "press_key", {"key": "move_right", "duration": 0.01})
        return capture, inputs, observation, result

    capture, inputs, observation, result = asyncio.run(scenario())
    assert capture.calls == 1
    assert observation.image == b"BMP-frame"
    assert result.success
    assert inputs.events[:2] == [("down", "d"), ("up", "d")]


def test_cancel_releases_held_keys():
    async def scenario():
        inputs = FakeInput()
        body = HollowKnightBody(FakeCapture(), inputs, max_duration=1.0)
        task = asyncio.create_task(
            body.call_tool("1", "press_key", {"key": "right", "duration": 0.5})
        )
        await asyncio.sleep(0.03)
        await body.cancel_current_action()
        result = await task
        return inputs, result, body

    inputs, result, body = asyncio.run(scenario())
    assert result.cancelled and not result.success
    assert ("release_all",) in inputs.events
    assert body.current_action is None


def test_keymap_json_and_default_names(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"jump": "space"}), encoding="utf-8")
    assert KeyMap.from_json(path).resolve("jump") == "space"
    assert DEFAULT_HOLLOW_KNIGHT_KEYS["jump"] == "space"


def test_run_action_sequence_executes_steps_in_order():
    async def scenario():
        inputs = FakeInput()
        body = HollowKnightBody(FakeCapture(), inputs, keymap={"right": "d", "jump": "space"})
        result = await body.call_tool(
            "sequence-1",
            "run_action_sequence",
            {
                "actions": [
                    {"tool": "press_key", "arguments": {"key": "right", "duration": 0.001}},
                    {"tool": "press_key", "arguments": {"key": "jump", "duration": 0.001}},
                ]
            },
        )
        return result, inputs.events

    result, events = asyncio.run(scenario())
    assert result.success
    assert events[:4] == [("down", "d"), ("up", "d"), ("down", "space"), ("up", "space")]


def test_run_action_sequence_stops_after_failed_step():
    async def scenario():
        inputs = FakeInput()
        body = HollowKnightBody(FakeCapture(), inputs, keymap={"right": "d"})
        result = await body.call_tool(
            "sequence-1",
            "run_action_sequence",
            {
                "actions": [
                    {"tool": "press_key", "arguments": {"key": "right", "duration": 0.001}},
                    {"tool": "press_key", "arguments": {"key": "missing", "duration": 0.001}},
                ]
            },
        )
        return result, inputs.events

    result, events = asyncio.run(scenario())
    assert not result.success
    assert "step 1 failed" in result.output
    assert events == [("down", "d"), ("up", "d")]


def test_run_action_sequence_can_be_cancelled_as_one_action():
    async def scenario():
        inputs = FakeInput()
        body = HollowKnightBody(FakeCapture(), inputs, keymap={"right": "d", "jump": "space"})
        task = asyncio.create_task(
            body.call_tool(
                "sequence-1",
                "run_action_sequence",
                {
                    "actions": [
                        {"tool": "press_key", "arguments": {"key": "right", "duration": 0.5}},
                        {"tool": "press_key", "arguments": {"key": "jump", "duration": 0.5}},
                    ]
                },
            )
        )
        await asyncio.sleep(0.03)
        await body.cancel_current_action()
        return await task, inputs.events

    result, events = asyncio.run(scenario())
    assert result.cancelled and not result.success
    assert ("down", "d") in events
    assert ("down", "space") not in events
    assert ("release_all",) in events


def test_run_action_sequence_rejects_interleaved_action():
    async def scenario():
        inputs = FakeInput()
        body = HollowKnightBody(FakeCapture(), inputs, keymap={"right": "d"})
        sequence = asyncio.create_task(
            body.call_tool(
                "sequence-1",
                "run_action_sequence",
                {
                    "actions": [
                        {"tool": "press_key", "arguments": {"key": "right", "duration": 0.2}}
                    ]
                },
            )
        )
        await asyncio.sleep(0.03)
        interleaved = await body.call_tool(
            "single-1", "press_key", {"key": "right", "duration": 0.01}
        )
        await body.cancel_current_action()
        await sequence
        return interleaved

    result = asyncio.run(scenario())
    assert not result.success
    assert "another action is already running" in result.output
