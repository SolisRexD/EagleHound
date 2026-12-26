from __future__ import annotations

import json
import socket
import threading
import wave
from pathlib import Path

from eaglehound.voice import LoopbackCommandSender, MockRecognizer, PushToTalkController


def write_wav(path: Path, *, amplitude: int = 10000, frames: int = 3200) -> None:
    payload = (amplitude.to_bytes(2, "little", signed=True)) * frames
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(payload)


def loopback_server() -> tuple[socket.socket, list[dict], threading.Thread]:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    messages: list[dict] = []

    def receive() -> None:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            data = b""
            while True:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                data += chunk
        messages.append(json.loads(data.decode("utf-8").strip()))

    thread = threading.Thread(target=receive, daemon=True)
    thread.start()
    return server, messages, thread


def test_loopback_voice_command_is_json_and_local(tmp_path: Path) -> None:
    server, messages, _thread = loopback_server()
    try:
        audio = tmp_path / "voice.wav"
        write_wav(audio)
        sender = LoopbackCommandSender(port=server.getsockname()[1])
        controller = PushToTalkController(MockRecognizer("点击右上角设置"), sender, min_hold_ms=100)
        controller.press(1.0)
        result = controller.release(audio, now=1.2)
        _thread.join(timeout=1)
        assert result is not None
        assert messages == [{"type": "voice", "source": "voice", "text": "点击右上角设置"}]
        assert result.recognition_ms >= 0 and result.loopback_ms >= 0
    finally:
        server.close()


def test_short_hold_and_quiet_audio_are_discarded(tmp_path: Path) -> None:
    server, messages, _thread = loopback_server()
    try:
        quiet = tmp_path / "quiet.wav"
        write_wav(quiet, amplitude=0, frames=3200)
        controller = PushToTalkController(
            MockRecognizer("不要发送"),
            LoopbackCommandSender(port=server.getsockname()[1]),
            min_hold_ms=200,
        )
        controller.press(2.0)
        assert controller.release(quiet, now=2.1) is None
        assert messages == []
        assert not controller.pressed
    finally:
        server.close()


def test_release_without_press_is_ignored(tmp_path: Path) -> None:
    audio = tmp_path / "voice.wav"
    write_wav(audio)
    sender = LoopbackCommandSender(port=18101)
    controller = PushToTalkController(MockRecognizer("忽略"), sender)
    assert controller.release(audio, now=1.0) is None
