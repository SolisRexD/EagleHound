import asyncio
import json

import pytest

pytest.importorskip("websockets")
from websockets.asyncio.server import serve

from eaglehound.agent_app.body import FakeBody, Observation, ToolResult
from eaglehound.agent_app.inference import TextDelta, ToolCallRequest, TurnFinished
from eaglehound.agent_app.websocket import WebSocketInferenceSession


def test_realtime_session_streams_frames_and_reuses_connection():
    async def scenario():
        received = []
        response_count = 0

        async def handler(connection):
            nonlocal response_count
            await connection.send(json.dumps({"type": "session.created", "id": "sess-1"}))
            async for raw in connection:
                message = json.loads(raw)
                received.append(message)
                if message["type"] == "session.update":
                    await connection.send(json.dumps({"type": "session.updated"}))
                elif message["type"] == "input_audio_buffer.append":
                    response_count += 1
                    await connection.send(json.dumps({
                        "type": "response.created",
                        "response": {"id": f"resp-{response_count}"},
                    }))
                    await connection.send(json.dumps({
                        "type": "response.output_text.delta",
                        "delta": f"frame response {response_count}\n",
                    }))
                    await connection.send(json.dumps({
                        "type": "response.done",
                        "response": {"status": "completed"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("find target", FakeBody().tools())
            await session.push_observation(Observation(1, b"old"))
            await session.push_observation(Observation(2, b"new"))
            event_stream = session.events()
            events = [await asyncio.wait_for(anext(event_stream), 1) for _ in range(4)]
            await session.close()
            return received, events

    received, events = asyncio.run(scenario())
    assert isinstance(events[0], TextDelta)
    assert isinstance(events[1], TurnFinished)
    assert isinstance(events[2], TextDelta)
    assert isinstance(events[3], TurnFinished)
    frame_items = [item for item in received if item["type"] == "input_audio_buffer.append"]
    assert len(frame_items) == 2
    assert all(len(item["video_frames"]) == 1 for item in frame_items)
    assert [item["type"] for item in received].count("response.create") == 0
    assert any(item["type"] == "session.update" for item in received)


def test_realtime_session_parses_tool_call_and_sends_function_output():
    async def scenario():
        received = []
        response_count = 0

        async def handler(connection):
            nonlocal response_count
            await connection.send(json.dumps({"type": "session.created", "id": "sess-2"}))
            async for raw in connection:
                message = json.loads(raw)
                received.append(message)
                if message["type"] == "session.update":
                    await connection.send(json.dumps({"type": "session.updated"}))
                elif message["type"] == "input_audio_buffer.append":
                    response_count += 1
                    if response_count == 1:
                        await connection.send(json.dumps({
                            "type": "response.output_text.delta",
                            "delta": 'ACTION {"name":"move","arguments":{"direction":"right"}}\n',
                        }))
                    else:
                        await connection.send(json.dumps({
                            "type": "response.output_text.delta",
                            "delta": "continued",
                        }))
                    await connection.send(json.dumps({
                        "type": "response.done",
                        "response": {"status": "completed"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("move", FakeBody().tools())
            await session.push_observation(Observation(1, b"image"))
            event_stream = session.events()
            first = await asyncio.wait_for(anext(event_stream), 1)
            second = await asyncio.wait_for(anext(event_stream), 1)
            third = await asyncio.wait_for(anext(event_stream), 1)
            assert isinstance(first, TextDelta)
            assert isinstance(second, ToolCallRequest)
            assert isinstance(third, TurnFinished)
            await session.close()
            return received, second

    received, first = asyncio.run(scenario())
    assert first.arguments == {"direction": "right"}
    assert [item["type"] for item in received].count("response.create") == 0


def test_action_without_trailing_newline_flushes_on_response_done():
    async def scenario():
        async def handler(connection):
            await connection.send(json.dumps({"type": "session.created", "id": "sess-3"}))
            async for raw in connection:
                message = json.loads(raw)
                if message["type"] == "session.update":
                    await connection.send(json.dumps({"type": "session.updated"}))
                elif message["type"] == "input_audio_buffer.append":
                    await connection.send(json.dumps({
                        "type": "response.output_text.delta",
                        "delta": 'ACTION {"name":"press_key","arguments":{"key":"right"}}',
                    }))
                    await connection.send(json.dumps({
                        "type": "response.done",
                        "response": {"status": "completed"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("act", FakeBody().tools())
            await session.push_observation(Observation(1, b"image"))
            event_stream = session.events()
            events = [await asyncio.wait_for(anext(event_stream), 1) for _ in range(3)]
            await session.close()
            return events

    events = asyncio.run(scenario())
    assert isinstance(events[0], TextDelta)
    assert isinstance(events[1], ToolCallRequest)
    assert events[1].name == "press_key"
    assert events[1].arguments == {"key": "right"}
    assert isinstance(events[2], TurnFinished)


def test_tool_mode_none_skips_function_call_output():
    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({
                "type": "session.created",
                "id": "sess-4",
                "session": {"capabilities": {"tool_mode": "none"}},
            }))
            async for raw in connection:
                message = json.loads(raw)
                received.append(message)
                if message["type"] == "session.update":
                    await connection.send(json.dumps({"type": "session.updated"}))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("act", FakeBody().tools())
            await session.push_tool_result(ToolResult("call-1", "press_key", "done"))
            await asyncio.sleep(0.1)
            await session.close()
            return received

    received = asyncio.run(scenario())
    assert not any(
        item["type"] == "conversation.item.create"
        and item.get("item", {}).get("type") == "function_call_output"
        for item in received
    )


def test_realtime_session_parses_ril_and_streams_type_deltas():
    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "session.created", "id": "sess-ril"}))
            async for raw in connection:
                message = json.loads(raw)
                received.append(message)
                if message["type"] == "session.update":
                    await connection.send(json.dumps({"type": "session.updated"}))
                elif message["type"] == "input_audio_buffer.append":
                    await connection.send(json.dumps({
                        "type": "response.output_text.delta",
                        "delta": '«type!"你好',
                    }))
                    await connection.send(json.dumps({
                        "type": "response.output_text.delta",
                        "delta": '世界"»«click!0.5,0.25»',
                    }))
                    await connection.send(json.dumps({
                        "type": "response.done",
                        "response": {"status": "completed"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = WebSocketInferenceSession(f"ws://127.0.0.1:{port}", "demo")
            await session.start("desktop", FakeBody().tools())
            await session.push_observation(Observation(1, b"image"))
            event_stream = session.events()
            events = [await asyncio.wait_for(anext(event_stream), 1) for _ in range(7)]
            await session.close()
            return received, events

    received, events = asyncio.run(scenario())
    ril = [event for event in events if isinstance(event, ToolCallRequest)]
    assert [event.name for event in ril] == ["type_text_delta", "type_text_delta", "type_text_delta", "mouse_click"]
    assert ril[0].arguments["text"] == "你好"
    assert ril[1].arguments["text"] == "世界"
    assert ril[2].arguments["final"] is True
    assert ril[2].arguments["text"] == ""
    assert ril[3].arguments == {"x": 0.5, "y": 0.25, "button": "left"}
    frame = next(item for item in received if item["type"] == "input_audio_buffer.append")
    assert "elapsed_ms_since_last_action=unknown" in frame["text"]
