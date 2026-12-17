import asyncio
import json

from eaglehound.agent_app.game_body import (
    DEFAULT_HOLLOW_KNIGHT_KEYS,
    HollowKnightBody,
    KeyMap,
)


class FakeCapture:
    def __init__(self):
        self.calls = 0

    def capture(self):
        self.calls += 1
        return b"BMP-frame"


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
        task = asyncio.create_task(body.call_tool("1", "press_key", {"key": "right", "duration": 0.5}))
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
