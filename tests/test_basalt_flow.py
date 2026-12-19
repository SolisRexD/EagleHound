import asyncio
import json
import struct
import zlib

import pytest

pytest.importorskip("websockets")
from websockets.asyncio.server import serve

from eaglehound.agent_app.basalt_flow import BasaltFlowSession, png_to_rgb
from eaglehound.agent_app.body import Observation
from eaglehound.agent_app.game_body import _encode_png
from eaglehound.agent_app.inference import SessionError, TextDelta, TurnFinished
from eaglehound.agent_app.observer import ObserverBody
from eaglehound.agent_app.runtime import Agent


def _kinds(received):
    return [message["type"] if kind == "json" else "binary" for kind, message in received]


def _png_chunk(kind, data):
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def test_start_ready_and_frame_binary_format():
    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 79}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    await connection.send(json.dumps(
                        {"type": "frame_ok", "pos": 162, "vis_tokens": 83, "encode_ms": 6.2}
                    ))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    await connection.send(json.dumps(
                        {"type": "text_delta", "text": '{"summary":"ok","changed":true}'}
                    ))
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"gen": 12, "prompt_tokens": 162, "pp_ms": 40,
                                    "dec_ms": 90, "finish": "stop", "tok_s": 120},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}")
            await session.start("watch the stream", ())
            rgb = bytes(range(18))
            await session.push_observation(Observation(1, rgb=rgb, width=3, height=2))
            await session.commit_observation()
            stream = session.events()
            events = [await asyncio.wait_for(anext(stream), 2) for _ in range(2)]
            await asyncio.sleep(0.05)
            await session.close()
            return received, events

    received, events = asyncio.run(scenario())
    start = next(m for k, m in received if k == "json" and m["type"] == "start")
    assert start["effort"] == "off" and start["max_new"] == 1
    assert start["grammar"]["kind"] == "json_schema"
    assert start["grammar"]["schema"]["properties"]["summary"]["type"] == "string"
    assert start["grammar"]["schema"]["properties"]["changed"]["type"] == "boolean"
    assert "watch the stream" in start["system"]
    frame = next(m for k, m in received if k == "json" and m["type"] == "frame")
    assert frame["fmt"] == "rgb" and frame["w"] == 3 and frame["h"] == 2
    assert frame["bytes"] == 18
    assert frame["text"] == "\n<|im_end|>\n<|im_start|>assistant\n"
    assert [m for k, m in received if k == "binary"] == [bytes(range(18))]
    kinds = _kinds(received)
    assert kinds[kinds.index("frame") + 1] == "binary"
    assert "step" in kinds
    assert isinstance(events[0], TextDelta)
    assert isinstance(events[1], TurnFinished) and events[1].reason == "stop"
    assert "end" in kinds


def test_latest_frame_wins_with_single_in_flight_turn():
    async def scenario():
        received = []
        step_count = 0

        async def handler(connection):
            nonlocal step_count
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    step_count += 1
                    if step_count == 1:
                        await asyncio.sleep(0.15)
                    await connection.send(json.dumps(
                        {"type": "text_delta", "text": f"turn {step_count}"}
                    ))
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"finish": "stop", "prompt_tokens": 10},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}", dedup=False)
            await session.start("watch", ())
            await session.push_observation(Observation(1, rgb=b"\x01" * 6, width=2, height=1))
            await session.commit_observation()
            await asyncio.sleep(0.03)
            await session.push_observation(Observation(2, rgb=b"\x02" * 6, width=2, height=1))
            await session.commit_observation()
            await session.push_observation(Observation(3, rgb=b"\x03" * 6, width=2, height=1))
            await session.commit_observation()
            stream = session.events()
            events = [await asyncio.wait_for(anext(stream), 2) for _ in range(4)]
            await session.close()
            return received, events

    received, events = asyncio.run(scenario())
    assert _kinds(received).count("frame") == 2
    assert [m for k, m in received if k == "binary"] == [b"\x01" * 6, b"\x03" * 6]
    assert [type(event) for event in events] == [TextDelta, TurnFinished, TextDelta, TurnFinished]
    assert events[0].text == "turn 1" and events[2].text == "turn 2"
    assert events[2].turn_id > events[0].turn_id


def test_user_message_interrupts_in_flight_turn():
    async def scenario():
        received = []
        step_count = 0

        async def handler(connection):
            nonlocal step_count
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    step_count += 1
                    if step_count > 1:
                        await connection.send(json.dumps(
                            {"type": "text_delta", "text": "re-answer"}
                        ))
                        await connection.send(json.dumps({
                            "type": "turn_finished",
                            "metrics": {"finish": "stop", "prompt_tokens": 10},
                        }))
                elif message["type"] == "interrupt":
                    await connection.send(json.dumps({
                        "type": "turn_finished", "metrics": {"finish": "interrupted"},
                    }))
                elif message["type"] == "user":
                    await connection.send(json.dumps({"type": "user_ok", "pos": 200}))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}")
            await session.start("watch", ())
            await session.push_observation(Observation(1, rgb=b"\x01" * 6, width=2, height=1))
            await session.commit_observation()
            await asyncio.sleep(0.03)
            await session.push_user_message("look left")
            stream = session.events()
            events = [await asyncio.wait_for(anext(stream), 2) for _ in range(2)]
            await session.close()
            return received, events

    received, events = asyncio.run(scenario())
    kinds = _kinds(received)
    assert kinds.count("interrupt") == 1
    assert kinds.index("interrupt") < kinds.index("user") < len(kinds) - 1
    user = next(m for k, m in received if k == "json" and m["type"] == "user")
    assert user["text"] == "look left"
    assert kinds.count("step") == 2
    assert isinstance(events[0], TextDelta) and events[0].text == "re-answer"
    assert isinstance(events[1], TurnFinished) and events[1].reason == "stop"


def test_cancel_discards_stale_turn_events():
    async def scenario():
        received = []
        step_count = 0

        async def handler(connection):
            nonlocal step_count
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    step_count += 1
                    if step_count > 1:
                        await connection.send(json.dumps({"type": "text_delta", "text": "fresh"}))
                        await connection.send(json.dumps({
                            "type": "turn_finished", "metrics": {"finish": "stop"},
                        }))
                elif message["type"] == "interrupt":
                    await connection.send(json.dumps({"type": "text_delta", "text": "stale"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished", "metrics": {"finish": "interrupted"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}")
            await session.start("watch", ())
            await session.push_observation(Observation(1, rgb=b"\x01" * 6, width=2, height=1))
            await session.commit_observation()
            await asyncio.sleep(0.03)
            await session.cancel_turn()
            await asyncio.sleep(0.1)
            await session.push_user_message("continue")
            stream = session.events()
            events = [await asyncio.wait_for(anext(stream), 2) for _ in range(2)]
            await session.close()
            return received, events

    _received, events = asyncio.run(scenario())
    assert isinstance(events[0], TextDelta) and events[0].text == "fresh"
    assert events[0].turn_id > 1
    assert isinstance(events[1], TurnFinished)
    assert all(getattr(event, "text", "") != "stale" for event in events)


def test_auto_compact_after_compact_every_frames():
    async def scenario():
        received = []
        step_count = 0

        async def handler(connection):
            nonlocal step_count
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    step_count += 1
                    await connection.send(json.dumps(
                        {"type": "text_delta", "text": f"frame {step_count} summary"}
                    ))
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"finish": "stop", "prompt_tokens": 100},
                    }))
                elif message["type"] == "compact":
                    await connection.send(json.dumps(
                        {"type": "compact_ok", "root_len": 79, "pos": 95}
                    ))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}", compact_every=2, dedup=False)
            await session.start("watch", ())
            stream = session.events()
            for index in range(1, 4):
                await session.push_observation(
                    Observation(index, rgb=bytes([index]) * 6, width=2, height=1)
                )
                await session.commit_observation()
                for _ in range(2):
                    await asyncio.wait_for(anext(stream), 2)
            await session.close()
            return received

    received = asyncio.run(scenario())
    kinds = _kinds(received)
    assert kinds.count("compact") == 1
    compact = next(m for k, m in received if k == "json" and m["type"] == "compact")
    assert len(compact["summary"]) <= 200
    assert "frame 2" in compact["summary"]
    frame_indices = [i for i, kind in enumerate(kinds) if kind == "frame"]
    assert len(frame_indices) == 3
    assert kinds.index("compact") < frame_indices[2]


def test_auto_compact_on_prompt_token_watermark():
    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    await connection.send(json.dumps({"type": "text_delta", "text": "long ctx"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"finish": "stop", "prompt_tokens": 25000},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}", compact_every=0)
            await session.start("watch", ())
            await session.push_observation(Observation(1, rgb=b"\x01" * 6, width=2, height=1))
            await session.commit_observation()
            stream = session.events()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            await asyncio.sleep(0.05)
            await session.close()
            return received

    received = asyncio.run(scenario())
    compacts = [m for k, m in received if k == "json" and m["type"] == "compact"]
    assert len(compacts) == 1
    assert compacts[0]["summary"] == "long ctx"


def test_dedup_skips_identical_frame_bytes():
    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    await connection.send(json.dumps({"type": "text_delta", "text": "seen"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished", "metrics": {"finish": "stop"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}")
            await session.start("watch", ())
            stream = session.events()
            await session.push_observation(Observation(1, rgb=b"\x01" * 6, width=2, height=1))
            await session.commit_observation()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            await session.push_observation(Observation(2, rgb=b"\x01" * 6, width=2, height=1))
            await session.commit_observation()
            await asyncio.sleep(0.1)
            await session.push_observation(Observation(3, rgb=b"\x02" * 6, width=2, height=1))
            await session.commit_observation()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            await session.close()
            return received

    received = asyncio.run(scenario())
    assert _kinds(received).count("frame") == 2
    assert [m for k, m in received if k == "binary"] == [b"\x01" * 6, b"\x02" * 6]


def test_png_to_rgb_matches_known_pixels():
    bgra = bytes([10, 20, 30, 255, 40, 50, 60, 255, 70, 80, 90, 255, 100, 110, 120, 255])
    png = _encode_png(2, 2, bgra)
    width, height, rgb = png_to_rgb(png)
    assert (width, height) == (2, 2)
    assert rgb == bytes([30, 20, 10, 60, 50, 40, 90, 80, 70, 120, 110, 100])


def test_png_to_rgb_handles_all_row_filters():
    width, height, bpp = 3, 5, 3
    rows = [bytes((index * 7 + offset * 13) % 256 for offset in range(width * bpp))
            for index in range(height)]

    def paeth(left, up, upper_left):
        estimate = left + up - upper_left
        da, db, dc = abs(estimate - left), abs(estimate - up), abs(estimate - upper_left)
        if da <= db and da <= dc:
            return left
        return up if db <= dc else upper_left

    raw = bytearray()
    prev = bytes(width * bpp)
    for filter_type, row in enumerate(rows):
        raw.append(filter_type)
        for index, value in enumerate(row):
            left = row[index - bpp] if index >= bpp else 0
            up = prev[index]
            upper_left = prev[index - bpp] if index >= bpp else 0
            if filter_type == 0:
                predictor = 0
            elif filter_type == 1:
                predictor = left
            elif filter_type == 2:
                predictor = up
            elif filter_type == 3:
                predictor = (left + up) >> 1
            else:
                predictor = paeth(left, up, upper_left)
            raw.append((value - predictor) & 0xFF)
        prev = row
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _png_chunk(b"IEND", b"")
    )
    decoded_width, decoded_height, rgb = png_to_rgb(png)
    assert (decoded_width, decoded_height) == (width, height)
    assert rgb == b"".join(rows)


def test_png_observation_is_sent_as_rgb_binary():
    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    await connection.send(json.dumps({"type": "text_delta", "text": "ok"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished", "metrics": {"finish": "stop"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}")
            await session.start("watch", ())
            png = _encode_png(2, 1, bytes([10, 20, 30, 255, 40, 50, 60, 255]))
            await session.push_observation(Observation(1, image=png))
            await session.commit_observation()
            stream = session.events()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            await session.close()
            return received

    received = asyncio.run(scenario())
    frame = next(m for k, m in received if k == "json" and m["type"] == "frame")
    assert frame["fmt"] == "rgb" and frame["w"] == 2 and frame["h"] == 1 and frame["bytes"] == 6
    assert [m for k, m in received if k == "binary"] == [bytes([30, 20, 10, 60, 50, 40])]


def test_jpeg_observation_passes_through_with_dimensions():
    sof = b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", 4, 6)
    sof += b"\x03" + bytes(9)
    jpeg = b"\xff\xd8" + sof + b"\xff\xd9"

    async def scenario():
        received = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    await connection.send(json.dumps({"type": "text_delta", "text": "ok"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished", "metrics": {"finish": "stop"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}")
            await session.start("watch", ())
            await session.push_observation(Observation(1, image=jpeg))
            await session.commit_observation()
            stream = session.events()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            await session.close()
            return received

    received = asyncio.run(scenario())
    frame = next(m for k, m in received if k == "json" and m["type"] == "frame")
    assert frame["fmt"] == "jpeg" and frame["w"] == 6 and frame["h"] == 4
    assert frame["bytes"] == len(jpeg)
    assert [m for k, m in received if k == "binary"] == [jpeg]


def test_agent_commit_on_observation_drives_flow():
    class RawCapture:
        width, height = 2, 1

        def capture(self):
            return b"\x01\x02\x03\x04\x05\x06"

    async def scenario():
        received = []
        agent_events = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", raw))
                    continue
                message = json.loads(raw)
                received.append(("json", message))
                if message["type"] == "step":
                    await connection.send(json.dumps({"type": "text_delta", "text": "watched"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished", "metrics": {"finish": "stop"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}"

            passive = Agent(BasaltFlowSession(url), ObserverBody(RawCapture()))
            await passive.start("watch")
            await passive.observe()
            await asyncio.sleep(0.1)
            await passive.close()
            assert not any(k == "json" and m["type"] == "frame" for k, m in received)

            flowing = Agent(
                BasaltFlowSession(url),
                ObserverBody(RawCapture()),
                agent_events.append,
                commit_on_observation=True,
            )
            await flowing.start("watch")
            await flowing.observe()
            for _ in range(40):
                if any(event.kind == "turn_finished" for event in agent_events):
                    break
                await asyncio.sleep(0.05)
            await flowing.close()
            return received, agent_events

    received, agent_events = asyncio.run(scenario())
    assert _kinds(received).count("frame") == 1
    assert [m for k, m in received if k == "binary"] == [b"\x01\x02\x03\x04\x05\x06"]
    assert any(event.kind == "text" and event.message == "watched" for event in agent_events)
    assert any(event.kind == "turn_finished" for event in agent_events)


def test_connection_drop_surfaces_error_instead_of_dying_silently():
    class DroppingWS:
        def __init__(self):
            self.sent = []
            self._yielded = False

        async def send(self, data):
            self.sent.append(data)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._yielded:
                self._yielded = True
                return json.dumps({"type": "ready", "root_len": 10})
            raise ConnectionResetError("simulated drop")

        async def close(self):
            pass

    async def scenario():
        ws = DroppingWS()
        session = BasaltFlowSession("", websocket=ws)
        await session.start("observe", [])
        stream = session.events()
        event = await asyncio.wait_for(anext(stream), 2)
        assert isinstance(event, SessionError)
        assert "connection lost" in event.message
        await session.close()

    asyncio.run(scenario())


def test_start_surfaces_server_error_immediately_and_normalizes_bare_grammar():
    class RejectingWS:
        def __init__(self):
            self.sent = []
            self._served = False

        async def send(self, data):
            self.sent.append(data)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._served:
                self._served = True
                return json.dumps({"type": "error", "message": "ERR SESS_START grammar: missing kind"})
            raise StopAsyncIteration

        async def close(self):
            pass

    async def scenario():
        ws = RejectingWS()
        bare = {"type": "object", "properties": {"a": {"type": "string"}}}
        session = BasaltFlowSession("", grammar=bare, connect_timeout=5.0, websocket=ws)
        with pytest.raises(RuntimeError, match="missing kind"):
            await asyncio.wait_for(session.start("observe", []), 1.0)
        start_msg = json.loads(ws.sent[0])
        assert start_msg["grammar"] == {"kind": "json_schema", "schema": bare}
        await session.close()

    asyncio.run(scenario())


def test_concurrent_commit_during_slow_send_never_pipelines_two_steps():
    async def scenario():
        in_flight = 0
        max_in_flight = 0
        received = []

        async def handler(connection):
            nonlocal in_flight, max_in_flight
            await connection.send(json.dumps({"type": "ready", "root_len": 10}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    received.append(("binary", len(raw)))
                    continue
                msg = json.loads(raw)
                received.append(("json", msg["type"]))
                if msg["type"] == "step":
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    await asyncio.sleep(0.03)
                    await connection.send(json.dumps({
                        "type": "text_delta",
                        "text": '{"summary":"完整描述","key_event":"","changed":true}',
                    }))
                    in_flight -= 1
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"finish": "stop", "prompt_tokens": 120},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}", dedup=False)
            await session.start("watch", ())
            # Fire concurrent commits while frame+step sends are awaiting
            await session.push_observation(Observation(1, rgb=b"\x01" * 12, width=2, height=2))
            t1 = asyncio.create_task(session.commit_observation())
            await asyncio.sleep(0)
            await session.push_observation(Observation(2, rgb=b"\x02" * 12, width=2, height=2))
            t2 = asyncio.create_task(session.commit_observation())
            await asyncio.gather(t1, t2)
            stream = session.events()
            collected = [await asyncio.wait_for(anext(stream), 2) for _ in range(4)]
            await session.close()
            return max_in_flight, collected

    max_in_flight, collected = asyncio.run(scenario())
    assert max_in_flight == 1
    texts = [e.text for e in collected if isinstance(e, TextDelta)]
    assert texts == [
        '{"summary":"完整描述","key_event":"","changed":true}',
        '{"summary":"完整描述","key_event":"","changed":true}',
    ]


def test_rolling_memory_preserves_user_directives_and_milestones_across_idle_compaction():
    async def scenario():
        compacts = []
        step_index = 0
        replies = [
            '{"summary":"收到，按空洞骑士规则观察。","key_event":"","changed":false}',
            '{"summary":"主角进入德特茅斯广场中央，上方有长椅和NPC。","key_event":"进入德特茅斯","changed":true}',
            '{"summary":"主角静止站在发光物体前，画面无明显变化。","key_event":"","changed":false}',
            '{"summary":"主角静止站在发光物体前，画面无明显变化。","key_event":"","changed":false}',
            '{"summary":"主角静止站在发光物体前，画面无明显变化。","key_event":"","changed":false}',
        ]

        async def handler(connection):
            nonlocal step_index
            await connection.send(json.dumps({"type": "ready", "root_len": 64}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                if msg["type"] == "step":
                    reply = replies[min(step_index, len(replies) - 1)]
                    step_index += 1
                    await connection.send(json.dumps({"type": "text_delta", "text": reply}))
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"finish": "stop", "prompt_tokens": 500},
                    }))
                elif msg["type"] == "compact":
                    compacts.append(msg["summary"])
                    await connection.send(json.dumps({"type": "compact_ok", "root_len": 64, "pos": 100}))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(f"ws://127.0.0.1:{port}", compact_every=4, dedup=False)
            await session.start("watch", ())
            stream = session.events()
            await session.push_user_message("这是空洞骑士，请关注血量面具与骨钉动作")
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            for idx in range(1, 5):
                await session.push_observation(Observation(idx, rgb=bytes([idx * 20]) * 6, width=2, height=1))
                await session.commit_observation()
                for _ in range(2):
                    await asyncio.wait_for(anext(stream), 2)
            await session.close()
            return compacts

    compacts = asyncio.run(scenario())
    assert len(compacts) == 1
    assert "这是空洞骑士" in compacts[0]
    assert "进入德特茅斯" in compacts[0]


def test_perceptual_diff_gating_skips_minor_jitter_and_allows_heartbeat_and_motion():
    async def scenario():
        frames = []

        async def handler(connection):
            await connection.send(json.dumps({"type": "ready", "root_len": 0}))
            async for raw in connection:
                if isinstance(raw, bytes):
                    frames.append(raw)
                    continue
                msg = json.loads(raw)
                if msg["type"] == "step":
                    await connection.send(json.dumps({"type": "text_delta", "text": "ok"}))
                    await connection.send(json.dumps({
                        "type": "turn_finished",
                        "metrics": {"finish": "stop"},
                    }))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = BasaltFlowSession(
                f"ws://127.0.0.1:{port}",
                min_frame_diff=2.0,
                min_changed_ratio=0.05,
                idle_heartbeat_s=0.15,
            )
            await session.start("watch", ())
            stream = session.events()
            base = bytes([100] * 300)
            jitter = bytes([101] * 300)  # MAD=1.0 < 2.0, changed_ratio=0
            motion = bytes([150] * 300)  # MAD=50.0 >= 2.0
            await session.push_observation(Observation(1, rgb=base, width=10, height=10))
            await session.commit_observation()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            # Minor jitter inside heartbeat window should be skipped
            await session.push_observation(Observation(2, rgb=jitter, width=10, height=10))
            await session.commit_observation()
            await asyncio.sleep(0.05)
            assert len(frames) == 1
            # Real motion should pass immediately
            await session.push_observation(Observation(3, rgb=motion, width=10, height=10))
            await session.commit_observation()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            assert len(frames) == 2
            # After heartbeat interval elapses, minor jitter passes as heartbeat
            await asyncio.sleep(0.18)
            await session.push_observation(Observation(4, rgb=bytes([151] * 300), width=10, height=10))
            await session.commit_observation()
            for _ in range(2):
                await asyncio.wait_for(anext(stream), 2)
            await session.close()
            return frames

    frames = asyncio.run(scenario())
    assert len(frames) == 3


def test_gui_parse_observer_reply_and_hollow_knight_preset():
    from eaglehound.agent_app.gui import _parse_observer_reply, resolve_task

    summary, key_event, changed = _parse_observer_reply(
        '{"summary":"小骑士挥动骨钉攻击右侧敌人","key_event":"挥砍遇敌","changed":true}'
    )
    assert summary == "小骑士挥动骨钉攻击右侧敌人"
    assert key_event == "挥砍遇敌"
    assert changed is True
    assert "空洞骑士" in resolve_task(preset="hollow_knight")
    assert "骨钉" in resolve_task(preset="hollow_knight")
