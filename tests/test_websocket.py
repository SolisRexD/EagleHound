import asyncio
import base64
import json

import pytest

websockets = pytest.importorskip("websockets")
from websockets.asyncio.server import serve  # noqa: E402

from eaglehound.agent_app.body import FakeBody, Observation, ToolResult  # noqa: E402
from eaglehound.agent_app.inference import TextDelta, ToolCallRequest, TurnFinished  # noqa: E402
from eaglehound.agent_app.websocket import WebSocketInferenceSession  # noqa: E402


def test_websocket_session_overwrites_unsent_frames_and_consumes_events():
    async def scenario():
        received = []
        ready = asyncio.Event()

        async def handler(connection):
            async for raw in connection:
                message = json.loads(raw)
                received.append(message)
                if message["type"] == "session.start":
                    ready.set()
                    await connection.send(json.dumps({"type": "text.delta", "delta": "ready", "turn_id": 1}))
                    await connection.send(json.dumps({
                        "type": "tool_call",
                        "call_id": "call-1",
                        "name": "move",
                        "arguments": {"direction": "right"},
                        "turn_id": 1,
                    }))
                    await connection.send(json.dumps({"type": "turn.completed", "turn_id": 1}))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("find target", FakeBody().tools())
            await ready.wait()
            await session.push_observation(Observation(1, b"old", "old", {"marker": "old"}))
            await session.push_observation(Observation(2, b"new", "new", {"marker": "new"}))
            await session.push_user_message("continue")
            events = [await anext(session.events()) for _ in range(3)]
            await asyncio.sleep(0.05)
            await session.close()
            return received, events

    received, events = asyncio.run(scenario())
    assert isinstance(events[0], TextDelta)
    assert isinstance(events[1], ToolCallRequest)
    assert isinstance(events[2], TurnFinished)
    frames = [item for item in received if item["type"] == "input.frame"]
    assert len(frames) == 1
    assert frames[0]["frame_id"] == 2
    assert base64.b64decode(frames[0]["image_base64"]) == b"new"
    assert any(item["type"] == "input.user_message" for item in received)


def test_websocket_session_sends_tool_result_and_cancel():
    async def scenario():
        received = []

        async def handler(connection):
            async for raw in connection:
                received.append(json.loads(raw))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("task", ())
            await session.push_tool_result(ToolResult("call-1", "move", "done"))
            await session.cancel_turn()
            await asyncio.sleep(0.05)
            await session.close()
            return received

    received = asyncio.run(scenario())
    types = [item["type"] for item in received]
    assert types[:2] == ["session.start", "input.tool_result"]
    assert "turn.cancel" in types
