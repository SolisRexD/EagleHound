import asyncio
import io
import subprocess
import sys
from pathlib import Path

import pytest

from eaglehound.agent_app.observer import ObserverBody, PngSequenceCapturer, VideoCapturer


class FakeCapture:
    def __init__(self, data=b"PNG-frame"):
        self.calls = 0
        self.data = data

    def capture(self):
        self.calls += 1
        return self.data


class RawCapture:
    width, height = 2, 1

    def capture(self):
        return b"\x01\x02\x03\x04\x05\x06"


def test_observer_body_is_passive_and_observes_offline():
    async def scenario():
        capture = FakeCapture()
        body = ObserverBody(capture)
        assert body.tools() == ()
        observation = await body.observe()
        result = await body.call_tool("1", "press_key", {"key": "a"})
        await body.cancel_current_action()
        return capture, observation, result

    capture, observation, result = asyncio.run(scenario())
    assert capture.calls == 1
    assert observation.frame_id == 1
    assert observation.image == b"PNG-frame"
    assert observation.rgb is None
    assert not result.success
    assert "no tools" in result.output


def test_observer_body_wraps_raw_rgb_with_dimensions():
    observation = asyncio.run(ObserverBody(RawCapture()).observe())
    assert observation.rgb == b"\x01\x02\x03\x04\x05\x06"
    assert observation.width == 2 and observation.height == 1
    assert observation.image is None


def test_png_sequence_capturer_reads_sorted_and_loops(tmp_path):
    (tmp_path / "003.png").write_bytes(b"c")
    (tmp_path / "001.png").write_bytes(b"a")
    (tmp_path / "002.png").write_bytes(b"b")
    capturer = PngSequenceCapturer(tmp_path)
    assert [capturer.capture() for _ in range(4)] == [b"a", b"b", b"c", b"a"]
    strict = PngSequenceCapturer(tmp_path, loop=False)
    assert [strict.capture() for _ in range(3)] == [b"a", b"b", b"c"]
    with pytest.raises(RuntimeError, match="exhausted"):
        strict.capture()


def test_png_sequence_capturer_rejects_empty_directory(tmp_path):
    with pytest.raises(FileNotFoundError, match="no PNG"):
        PngSequenceCapturer(tmp_path)


class FakeProcess:
    def __init__(self, data):
        self.stdout = io.BytesIO(data)
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


def test_video_capturer_command_frames_and_loop():
    frame_one = b"\x01" * 6
    frame_two = b"\x02" * 6
    processes = [FakeProcess(frame_one + frame_two), FakeProcess(frame_one)]
    commands = []

    def spawn(command, **kwargs):
        commands.append(command)
        assert kwargs.get("stdout") == subprocess.PIPE
        return processes.pop(0)

    capturer = VideoCapturer(
        "clip.mp4", width=2, height=1, ffmpeg_path=sys.executable, spawn=spawn
    )
    assert capturer.capture() == frame_one
    assert capturer.capture() == frame_two
    assert capturer.capture() == frame_one
    assert len(commands) == 2
    command = commands[0]
    assert command[0] == sys.executable
    assert command[command.index("-i") + 1] == "clip.mp4"
    assert command[command.index("-vf") + 1] == "scale=2:1"
    assert command[command.index("-pix_fmt") + 1] == "rgb24"
    assert command[command.index("-f") + 1] == "rawvideo"
    assert command[-1] == "pipe:1"


def test_video_capturer_without_loop_raises_at_eof():
    capturer = VideoCapturer(
        "clip.mp4",
        width=2,
        height=1,
        loop=False,
        ffmpeg_path=sys.executable,
        spawn=lambda command, **kwargs: FakeProcess(b"\x01" * 6),
    )
    assert capturer.capture() == b"\x01" * 6
    with pytest.raises(RuntimeError, match="video stream ended"):
        capturer.capture()


def test_video_capturer_missing_ffmpeg_has_clear_error():
    with pytest.raises(FileNotFoundError, match="ffmpeg not found"):
        VideoCapturer("clip.mp4", ffmpeg_path="Z:/definitely/missing/ffmpeg.exe")


@pytest.mark.skipif(
    not Path(r"D:\ffmpeg\bin\ffmpeg.exe").is_file(), reason="real ffmpeg not installed"
)
def test_video_capturer_decodes_real_video(tmp_path):
    video = tmp_path / "clip.mp4"
    subprocess.run(
        [
            r"D:\ffmpeg\bin\ffmpeg.exe", "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=16x8:rate=5:duration=0.4",
            "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(video),
        ],
        check=True,
        timeout=30,
    )
    capturer = VideoCapturer(video, width=8, height=4)
    try:
        frames = [capturer.capture() for _ in range(3)]
    finally:
        capturer.close()
    assert all(len(frame) == 8 * 4 * 3 for frame in frames)
    assert frames[0] != frames[1]
