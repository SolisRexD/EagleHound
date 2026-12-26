import asyncio
import json
import shutil
import subprocess
from unittest.mock import Mock

import pytest

pytest.importorskip("websockets")
pytest.importorskip("PIL")

from PIL import Image

from eaglehound.agent_app.basalt_flow import BasaltFlowSession
from eaglehound.agent_app.body import Observation
from eaglehound.agent_app.inference import SessionError, TurnFinished
from eaglehound.agent_app.runtime import Agent
from eaglehound.agent_app.vision import VisionWindow, format_vision, negotiate_vision
from eaglehound.stream_smoke import action_stats, cadence, prepare, replay


def packet(seq=1, **changes):
    return {
        "type": "frame_ok",
        "fusion": "b",
        "vis_tokens": 236,
        "pos": 400,
        "history_rows": 16,
        "history_frames": int(seq > 1),
        "packet_bytes": 966656,
        "source_seq": seq,
        "completed": seq,
        "pts_ms": 40 * (seq - 1),
        "transport": "pinned",
        "compress_ms": 1.25,
        "xfer_ms": 0.5,
        "encode_ms": 5,
        **changes,
    }


class Socket:
    def __init__(self, capabilities):
        self.messages = asyncio.Queue()
        self.writes = []
        self.emit(type="ready", capabilities=capabilities)

    def emit(self, **message):
        self.messages.put_nowait(json.dumps(message))

    async def send(self, raw):
        self.writes.append(json.loads(raw) if isinstance(raw, str) else raw)

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.messages.get()

    async def close(self):
        pass


def frame(seq):
    return Observation(
        seq, rgb=bytes(3 * 4 * 2), width=4, height=2, metadata={"pts_ms": (seq - 1) * 40}
    )


def test_vision_modes_are_opt_in_and_engine_bound():
    assert negotiate_vision("off", {"capabilities": ["vision_b236"]}) == "off"
    assert negotiate_vision("b", {"capabilities": ["evict_vision"]}) == "a2"
    assert negotiate_vision("a2", {}) == "a2"
    with pytest.raises(ValueError, match="without a compressor"):
        negotiate_vision("a2", {"capabilities": ["vision_b236"]})


@pytest.mark.parametrize(
    "capabilities", [["vision_b160"], ["vision_b160", "vision_b236"], {"vision_b236": True}, [1]]
)
def test_incompatible_ready_cannot_send_images(capabilities):
    async def scenario():
        socket = Socket(capabilities)
        session = BasaltFlowSession("", websocket=socket, vision_mode="b")
        with pytest.raises(RuntimeError, match="vision_b160|capabilities"):
            await session.start("", ())
        with pytest.raises(RuntimeError, match="not ready"):
            await session.push_observation(frame(1))
        await session.close()
        assert [msg["type"] for msg in socket.writes] == ["start", "end"]

    asyncio.run(scenario())


def test_counter_rates_exclude_first_sample_and_skipped_sources():
    window = VisionWindow("b", "b")
    first = window.receipt(packet(), 0)
    assert first["vit_hz"] is None
    assert window.decision_hz(0.1) is None
    metrics = window.receipt(packet(10, completed=5), 0.25)
    metrics["dec_hz"] = window.decision_hz(0.6)
    assert metrics["vit_hz"] == 16
    assert metrics["dec_hz"] == 2
    assert "236vt | comp_ms=1.25 xfer_ms=0.50 | ViT Hz=16.00 Dec Hz=2.00" in format_vision(metrics)
    with pytest.raises(ValueError, match="stale"):
        window.receipt(packet(10, completed=5), 1)


def test_agent_gui_displays_telemetry_without_opening_a_window():
    from eaglehound.agent_app.gui import AgentApp

    metrics = VisionWindow("b", "b").receipt(packet(), 1)
    metrics["dec_hz"] = None
    events = []
    agent = Agent(Mock(), Mock(), on_event=events.append)
    asyncio.run(agent._handle_event(TurnFinished(1, "stop", metrics)))
    ui = Mock()
    ui._turn_buffers = {1: '{"summary":"test","changed":true}'}
    ui._last_displayed_summary = ""
    AgentApp._render_event(ui, events[0])
    ui.vision_status.configure.assert_called_once_with(text=format_vision(metrics))
    assert ui._record.call_args.args[0]["vis_tokens"] == 236


@pytest.mark.parametrize(
    "changes",
    [
        {"fusion": "a2"}, {"vis_tokens": 160}, {"history_rows": 15}, {"packet_bytes": 655360},
        {"history_frames": 2}, {"transport": "unknown"}, {"compress_ms": -1},
        {"xfer_ms": float("nan")}, {"completed": 2},
    ],
)
def test_bad_receipt_never_steps(changes):
    async def scenario():
        socket = Socket(["vision_b236"])
        session = BasaltFlowSession("", websocket=socket, vision_mode="b", reconnect=False)
        await session.start("", ())
        await session.push_observation(frame(1))
        await session.commit_observation()
        assert socket.writes[-1]["type"] == "vision_latch"
        socket.emit(**packet(**changes))
        error = await asyncio.wait_for(anext(session.events()), 2)
        assert isinstance(error, SessionError)
        assert socket.writes[-1]["type"] == "vision_latch"
        with pytest.raises(RuntimeError, match="not ready"):
            await session.push_observation(frame(2))
        await session.close()

    asyncio.run(scenario())


def test_stream_during_decode_latches_latest_and_resets_after_compact():
    async def scenario():
        socket = Socket(["vision_b236"])
        session = BasaltFlowSession(
            "", websocket=socket, vision_mode="b", compact_every=2, reconnect=False
        )
        await session.start("", ())
        await session.push_observation(frame(1))
        await session.commit_observation()
        assert socket.writes[1] == {
            "type": "vision_offer", "fmt": "rgb", "w": 1024, "h": 576, "pts_ms": 0,
        }
        assert len(socket.writes[2]) == 1024 * 576 * 3
        assert socket.writes[3] == {"type": "vision_latch"}
        await session._handle_message(json.dumps(packet()))
        assert socket.writes[-1]["type"] == "step"
        for seq in (2, 3):
            await session.push_observation(frame(seq))
            await session.commit_observation()
            assert socket.writes[-2]["pts_ms"] == (seq - 1) * 40
        await session._handle_message('{"type":"turn_finished"}')
        assert socket.writes[-1]["type"] == "vision_latch"
        await session._handle_message(json.dumps(packet(3)))
        await session._handle_message('{"type":"turn_finished"}')
        assert socket.writes[-1]["type"] == "compact"
        await session.push_observation(frame(4))
        await session.commit_observation()
        assert socket.writes[-1]["type"] == "compact"
        await session._handle_message('{"type":"compact_ok"}')
        assert socket.writes[-3]["pts_ms"] == 120
        await session._handle_message(json.dumps(packet(1, pts_ms=120)))
        await session._handle_message('{"type":"turn_finished"}')
        events = session.events()
        results = [await anext(events) for _ in range(3)]
        assert all(isinstance(item, TurnFinished) for item in results)
        assert [item.vision["source_seq"] for item in results] == [1, 3, 1]
        assert results[-1].vision["dec_hz"] is None
        await session.close()

    asyncio.run(scenario())


def test_cancel_before_latch_drops_ack_and_rejects_repeated_pts():
    async def scenario():
        socket = Socket(["vision_b236"])
        session = BasaltFlowSession("", websocket=socket, vision_mode="b")
        await session.start("", ())
        await session.step_frames([frame(1)], context="observe")
        await session.cancel_turn()
        await session._handle_message(json.dumps(packet()))
        assert socket.writes[-1]["type"] == "vision_latch"
        await session.push_observation(frame(1))
        with pytest.raises(ValueError, match="strictly increasing"):
            await session.commit_observation()
        await session.close()

    asyncio.run(scenario())


def test_action_collapse_and_cadence_fail_closed():
    move = {"m": "R", "j": 0, "a": "N"}
    assert not action_stats([move] * 10)["noncollapsed"]
    assert not action_stats([move] * 30 + [dict(move, j=1)])["noncollapsed"]
    assert action_stats([move, move, dict(move, j=1)])["noncollapsed"]
    with pytest.raises(ValueError, match="Invalid MC"):
        action_stats([{"summary": "not an action"}])
    assert not cadence([0, 0.3, 0.6], 24)["cadence_ok"]
    assert not cadence([0, 0.1, 0.11, 0.125], 24)["cadence_ok"]


@pytest.mark.parametrize("kind,mode", [("gui", "a2"), ("mc", "b"), ("subtitled", "b")])
def test_local_media_loopback_and_jsonl(tmp_path, kind, mode):
    if kind == "gui":
        source = tmp_path / "desktop.png"
        Image.new("RGB", (320, 180), "white").save(source)
    else:
        if not shutil.which("ffmpeg"):
            pytest.skip("FFmpeg unavailable")
        source = tmp_path / "clip.mp4"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                "testsrc=size=160x90:rate=20:duration=1", "-c:v", "mpeg4", str(source),
            ],
            check=True,
        )
    frames = prepare(kind, source, 6, 12, 0)
    log_path = tmp_path / "replay.jsonl"
    result = asyncio.run(replay(kind, frames, 12, log_path, mock=mode))
    assert result["passed"]
    assert result["backend"] == "mock"
    assert result["fallback"] == (mode == "a2")
    assert result["vis_tokens"] == (224 if mode == "a2" else 236)
    assert result["offers"] == result["source_seq"] == 6
    assert result["vit_hz"] > 0 and result["dec_hz"] > 0
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [row["type"] for row in rows[:2]] == ["start", "ready"]
    assert rows[-1]["type"] == "summary"
    if kind == "mc":
        assert result["unique_actions"] > 1
    else:
        assert "noncollapsed" not in result
