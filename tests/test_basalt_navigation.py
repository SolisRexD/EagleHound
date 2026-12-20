"""Offline protocol races and a real MuJoCo episode against a scripted local gateway."""

import asyncio
import json
import os
import struct
import sys
from pathlib import Path

import pytest

from eaglehound.__main__ import main
from eaglehound.agent_app.body import Observation
from eaglehound.agent_app.inference import TextDelta, TurnFinished
from eaglehound.basalt_navigation import BasaltNavigation
from eaglehound.live import select_frames
from eaglehound.model import ModelError

ROOT = Path(__file__).resolve().parents[1]
DONE = '{"action":"finish","result":"found","reason":"seen"}'
SECRET = "basalt-test-secret"


class Socket:
    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()
        self.header = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.stepped = asyncio.Event()

    async def send(self, raw):
        if isinstance(raw, bytes):
            self.sent.append(raw)
            return
        message = json.loads(raw)
        self.sent.append(message)
        if message["type"] in {"frame", "frame_pair"}:
            self.header.set()
            await self.release.wait()
        elif message["type"] == "step":
            self.stepped.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.incoming.get()
        if raw is None:
            raise StopAsyncIteration
        return raw

    def emit(self, kind, **params):
        self.incoming.put_nowait(json.dumps({"type": kind, **params}))

    async def close(self):
        self.incoming.put_nowait(None)


@pytest.fixture
def navigation(monkeypatch):
    def raw_frames(images):
        return [Observation(index, rgb=rgb, width=1, height=1) for index, rgb in enumerate(images)]

    monkeypatch.setattr("eaglehound.basalt_navigation._rgb_frames", raw_frames)
    model = BasaltNavigation("ws://127.0.0.1", SECRET, prompt="plan", watch_prompt="watch")
    socket = Socket()
    model.session._websocket = socket
    return model, socket


@pytest.mark.parametrize("during_send", [True, False])
def test_cancel_watch_drains_pair_and_ignores_late_turn(navigation, during_send):
    async def run():
        model, socket = navigation
        socket.emit("ready")
        if during_send:
            socket.release.clear()
        watch = asyncio.create_task(model.decide("watch", "find", (b"abc", b"def"), 3))
        try:
            await asyncio.wait_for((socket.header if during_send else socket.stepped).wait(), 2)
            watch.cancel()
            await asyncio.sleep(0)
            socket.release.set()
            with pytest.raises(asyncio.CancelledError):
                await watch
            await model.session._events.put(TextDelta("old", 1))
            await model.session._events.put(TurnFinished(1))
            socket.stepped.clear()
            decision = asyncio.create_task(model.decide("plan", "fresh", (b"xyz",), 3))
            await asyncio.wait_for(socket.stepped.wait(), 2)
            socket.emit("text_delta", text='{"action":"pause"}')
            socket.emit("turn_finished", metrics={"finish": "cancel"})
            socket.emit("reasoning_delta", text="internal")
            socket.emit("text_delta", text=DONE[:4])
            socket.emit("text_delta", text=DONE[4:])
            socket.emit("turn_finished", metrics={"finish": "stop"})
            assert (await decision).text == DONE
        finally:
            await model.aclose()
        assert [item["type"] if isinstance(item, dict) else item for item in socket.sent] == [
            "start",
            "user",
            "frame_pair",
            struct.pack("<I", 3) + b"abcdef",
            "step",
            "interrupt",
            "compact",
            "user",
            "frame",
            b"xyz",
            "step",
            "end",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", ["start", "malformed", "metrics", "eof", "error", "cancel", "timeout"]
)
def test_protocol_failures_are_safe_model_errors(navigation, failure):
    async def run():
        model, socket = navigation
        if failure == "start":
            socket.emit("error", message=SECRET)
        else:
            socket.emit("ready")
        try:
            request = asyncio.create_task(
                model.decide("plan", "find", (b"abc",), 0.1 if failure == "timeout" else 2)
            )
            if failure != "start":
                await asyncio.wait_for(socket.stepped.wait(), 1)
                if failure == "eof":
                    await socket.close()
                elif failure == "malformed":
                    socket.incoming.put_nowait("[" + SECRET)
                elif failure == "error":
                    socket.emit("error", message=SECRET)
                elif failure == "metrics":
                    socket.emit("text_delta", text=DONE)
                    socket.emit("turn_finished", metrics=SECRET)
                elif failure == "cancel":
                    socket.emit("text_delta", text=DONE)
                    socket.emit("turn_finished", metrics={"finish": "cancel"})
            with pytest.raises(ModelError) as error:
                await request
            assert SECRET not in str(error.value)
            assert (error.value.kind == "timeout") == (failure == "timeout")
            if failure == "timeout":
                assert any(item == {"type": "interrupt"} for item in socket.sent)
        finally:
            await model.aclose()

    asyncio.run(run())


def test_selection_and_cli_reject_incompatible_options(monkeypatch, capsys):
    assert select_frames(range(8), 2, latest=True) == [6, 7]
    assert select_frames(range(8), 2) == [0, 7]
    for flags in (["--journal"], ["--watch-model", "other"], ["--images", "3"], ["--demo"]):
        monkeypatch.setattr(sys, "argv", ["eaglehound", "--basalt-url", "ws://localhost", *flags])
        with pytest.raises(SystemExit, match="2"):
            main()
    monkeypatch.setattr(sys, "argv", ["eaglehound", "--basalt-url", f"ws://{SECRET}@localhost"])
    with pytest.raises(SystemExit, match="2"):
        main()
    assert SECRET not in capsys.readouterr().err


@pytest.mark.simulation
@pytest.mark.parametrize("disconnect", [False, True], ids=["found", "watch_disconnect"])
def test_cli_mujoco_persistent_navigation(tmp_path, disconnect):
    pytest.importorskip("mujoco")
    server = pytest.importorskip("websockets.asyncio.server")
    from PIL import Image

    demo = json.loads((ROOT / "sim/mujoco/demo.json").read_bytes())
    connections = []
    messages = []
    frames = []
    plans = []

    async def handler(socket):
        connections.append((socket.request.path, socket.request.headers.get("Authorization")))
        checks = 0
        async for raw in socket:
            message = json.loads(raw)
            messages.append(message)
            kind = message["type"]
            if kind == "start":
                await socket.send('{"type":"ready","root_len":42}')
            elif kind == "user":
                mode, context = message["text"].strip().split("\n", 1)
                await socket.send('{"type":"user_ok"}')
            elif kind in {"frame", "frame_pair"}:
                frames.append((message, await socket.recv()))
                await socket.send('{"type":"frame_ok"}')
            elif kind == "interrupt":
                await socket.send('{"type":"text_delta","text":"discard me"}')
                await socket.send('{"type":"turn_finished","metrics":{"finish":"cancel"}}')
            elif kind == "compact":
                await socket.send('{"type":"compact_ok"}')
            elif kind == "step":
                tokens = 200
                if mode.startswith("主决策"):
                    plans.append(json.loads(context))
                    checks = 0
                    if len(plans) == 1:
                        tokens = 25000
                        action = demo[0]
                    elif len(plans) == 2:
                        action = demo[1]
                    elif len(plans) == 3:
                        moved = plans[-1]["history"][-1]["feedback"]["actual"][-1]["x"]
                        point = dict(demo[1]["waypoints"][0], x=1 - moved)
                        action = {"action": "trajectory", "waypoints": [point]}
                    else:
                        action = demo[len(plans) - 2]
                else:
                    checks += 1
                    if disconnect:
                        await socket.close(code=1011, reason=SECRET)
                        return
                    if len(plans) == 1 and checks == 2:
                        await socket.send('{"type":"text_delta","text":"{"}')
                        continue
                    if len(plans) == 2:
                        action = {"action": "pause", "observation": "核对前方"}
                    elif len(plans) == 3:
                        action = demo[-1]
                    else:
                        action = {"action": "continue"}
                await socket.send(json.dumps({"type": "text_delta", "text": json.dumps(action)}))
                await socket.send(
                    json.dumps(
                        {
                            "type": "turn_finished",
                            "metrics": {"finish": "stop", "prompt_tokens": tokens},
                        }
                    )
                )
            elif kind == "end":
                return

    async def run():
        async with server.serve(handler, "127.0.0.1", 0) as gateway:
            url = f"ws://127.0.0.1:{gateway.sockets[0].getsockname()[1]}"
            flags = ["--live", "--no-odometry", "--images", "1"] if disconnect else []
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "eaglehound",
                "--basalt-url",
                url,
                "--watch-after",
                "0.25",
                "--fps",
                "12",
                "--max-turns",
                "5",
                "--seconds",
                "30",
                "--output",
                str(tmp_path),
                *flags,
                cwd=ROOT,
                env=dict(
                    os.environ,
                    EAGLEHOUND_BASALT_API_KEY=SECRET,
                    EAGLEHOUND_API_KEY="other",
                    PYTHONUTF8="1",
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                output, _ = await asyncio.wait_for(process.communicate(), 45)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            assert SECRET.encode() not in output
            assert process.returncode == (1 if disconnect else 0), output.decode()

    asyncio.run(run())
    assert connections == [("/v1/stream/session", "Bearer " + SECRET)]
    kinds = [message["type"] for message in messages]
    (path,) = tmp_path.iterdir()
    result = json.loads((path / "result.json").read_bytes())
    events = list(map(json.loads, (path / "steps.jsonl").read_bytes().splitlines()))
    assert not any(
        SECRET.encode() in file.read_bytes() for file in path.rglob("*") if file.is_file()
    )
    if disconnect:
        assert result["termination"] == "model_error" and result["turns"] == 1
        assert events[0]["feedback"]["status"] == "interrupted"
        assert events[0]["feedback"]["actual"] is None
        assert plans[0]["state"]["odometry"] is None
        assert kinds.count("frame") == 2 and "frame_pair" not in kinds
        return
    assert kinds.count("start") == 1 and kinds[-1] == "end"
    assert kinds.count("compact") >= 2 and "interrupt" in kinds
    assert kinds.index("compact") < kinds.index("interrupt")
    assert messages[0]["grammar"]["kind"] == "json_schema"
    assert {"Watch", "Trajectory", "Finish"} <= messages[0]["grammar"]["schema"]["$defs"].keys()
    sent = json.dumps(messages, ensure_ascii=False)
    assert all(
        hidden not in sent for hidden in ("crate", "min_visible_fraction", "discard me", SECRET)
    )
    assert all(len(plan["history"]) <= 1 for plan in plans)
    assert plans[2]["history"][0]["watch_note"] == "核对前方"
    assert result["success"] and result["translated"] and result["initially_hidden"]
    assert events[0]["checks"][0]["verdict"]["action"] == "continue"
    assert events[0]["checks"][-1]["discarded"] == "motion_ended"
    assert events[1]["pause"] == "watch" and events[1]["feedback"]["status"] == "interrupted"
    assert events[2]["checks"][0]["error"] == "Invalid monitor response"
    assert events[2]["feedback"]["status"] == "completed"
    requests = [item for event in events for item in (event, *event.get("checks", []))]
    for event, (header, binary) in zip(requests, frames, strict=True):
        samples = event["inputs"]
        assert header["fmt"] == "rgb" and header["bytes"] == len(binary)
        images = []
        for sample in samples:
            with Image.open(path / sample["file"]) as image:
                assert image.size == (header["w"], header["h"])
                images.append(image.convert("RGB").tobytes())
        if len(images) == 2:
            assert samples[0]["frame_id"] + 1 == samples[1]["frame_id"]
            assert header["type"] == "frame_pair"
            assert binary == struct.pack("<I", len(images[0])) + images[0] + images[1]
        else:
            assert header["type"] == "frame" and binary == images[0]
