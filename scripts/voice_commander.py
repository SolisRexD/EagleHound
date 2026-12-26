from __future__ import annotations

import argparse
import array
import collections
import math
import os
import queue
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eaglehound.voice import LoopbackCommandSender, MockRecognizer, PushToTalkController
from eaglehound.voice.commander import make_sherpa_onnx_recognizer

SINGLE_CHAR_ALLOW = {"停", "好", "上", "下", "左", "右", "打", "跳"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Offline / always-on VAD voice-to-loopback commander")
    parser.add_argument("--audio", type=Path, help="offline mono 16-bit PCM WAV fixture")
    parser.add_argument("--text", help="deterministic shadow text instead of ASR")
    parser.add_argument("--port", type=int, default=18101)
    parser.add_argument("--model", type=Path, help="configured sherpa-onnx model path")
    parser.add_argument("--tokens", type=Path, help="sherpa-onnx tokens file")
    parser.add_argument("--language", default="zh")
    parser.add_argument("--min-hold-ms", type=int, default=120)
    parser.add_argument("--min-chars", type=int, default=2)
    parser.add_argument("--live", action="store_true", help="manual opt-in microphone mode (always-on VAD by default)")
    parser.add_argument("--ptt", action="store_true", help="use push-to-talk hotkey instead of always-on VAD")
    parser.add_argument("--key", default="f9", help="push-to-talk key when --ptt is set (avoid modifier keys like alt)")
    parser.add_argument("--mute-key", default="f8", help="non-modifier toggle key to mute/unmute in VAD mode (empty disables)")
    parser.add_argument("--rms-threshold", type=float, default=0.018, help="minimum RMS threshold for speech start in VAD mode")
    parser.add_argument("--silence-ms", type=int, default=380, help="trailing silence duration to flush utterance in VAD mode")
    parser.add_argument("--max-speech-ms", type=int, default=2600, help="max chunk length before streaming flush while talking continuously")
    return parser.parse_args(argv)


def pcm16_rms(chunk: bytes) -> float:
    if len(chunk) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(chunk)
    if sys.byteorder != "little":
        samples.byteswap()
    total = sum(s * s for s in samples)
    return math.sqrt(total / len(samples)) / 32768.0


def pcm16_to_floats(pcm: bytes) -> list[float]:
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    scale = 1.0 / 32768.0
    return [s * scale for s in samples]


def transcribe_pcm_fast(recognizer, pcm: bytes, sample_rate: int = 16000) -> tuple[str, float]:
    t0 = time.perf_counter()
    if getattr(recognizer, "_recognizer", None) is None:
        recognizer._recognizer = recognizer._factory(recognizer.model_path)
    stream = recognizer._recognizer.create_stream()
    stream.accept_waveform(sample_rate, pcm16_to_floats(pcm))
    recognizer._recognizer.decode_stream(stream)
    text = str(stream.result.text).strip()
    return text, (time.perf_counter() - t0) * 1000.0


def is_valid_utterance(text: str, min_chars: int) -> bool:
    cleaned = text.strip(" \t\r\n。，！？,.!?;；")
    if not cleaned:
        return False
    if cleaned in SINGLE_CHAR_ALLOW:
        return True
    return len(cleaned) >= min_chars


def run_live_vad(args: argparse.Namespace, recognizer, sender: LoopbackCommandSender) -> int:
    if os.environ.get("EAGLEHOUND_VOICE_ALLOW_LIVE") != "1":
        raise SystemExit("live mode requires EAGLEHOUND_VOICE_ALLOW_LIVE=1 and explicit manual launch")
    try:
        import sounddevice
    except ImportError as error:
        raise SystemExit("live VAD mode requires sounddevice package") from error

    muted = threading.Event()
    stop_event = threading.Event()
    utterance_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=8)

    if args.mute_key:
        try:
            import keyboard

            def toggle_mute(_event) -> None:
                if muted.is_set():
                    muted.clear()
                    print("[VOICE] MIC UNMUTED (常驻收音已恢复)", flush=True)
                else:
                    muted.set()
                    print("[VOICE] MIC MUTED (已静音，再按一次恢复)", flush=True)

            keyboard.on_press_key(args.mute_key, toggle_mute)
        except Exception as exc:
            print(f"[VOICE] mute hotkey '{args.mute_key}' unavailable ({exc}); running pure mic VAD", flush=True)

    def worker() -> None:
        while not stop_event.is_set():
            pcm = utterance_queue.get()
            if pcm is None:
                break
            try:
                text, rec_ms = transcribe_pcm_fast(recognizer, pcm, 16000)
                if not is_valid_utterance(text, args.min_chars):
                    continue
                res = sender.send(text)
                print(
                    f"[VOICE] sent={res.text!r} asr={rec_ms:.0f}ms tx={res.elapsed_ms:.1f}ms",
                    flush=True,
                )
            except Exception as exc:
                print(f"[VOICE] send/asr error: {exc}", flush=True)

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()

    sample_rate = 16000
    frame_ms = 30
    blocksize = sample_rate * frame_ms // 1000  # 480 samples
    pre_roll: collections.deque[bytes] = collections.deque(maxlen=6)  # 180 ms pre-roll
    speech_frames: list[bytes] = []
    in_speech = False
    silence_frames = 0
    speech_frame_count = 0
    silence_limit = max(2, args.silence_ms // frame_ms)
    max_speech_frames = max(10, args.max_speech_ms // frame_ms)
    min_speech_frames = max(3, args.min_hold_ms // frame_ms)

    calib_rms: list[float] = []
    calib_needed = 16  # ~480 ms ambient calibration
    threshold = args.rms_threshold

    def flush_speech() -> None:
        nonlocal in_speech, silence_frames, speech_frame_count
        if speech_frame_count >= min_speech_frames and speech_frames:
            pcm = b"".join(speech_frames)
            try:
                utterance_queue.put_nowait(pcm)
            except queue.Full:
                try:
                    utterance_queue.get_nowait()
                except queue.Empty:
                    pass
                utterance_queue.put_nowait(pcm)
        speech_frames.clear()
        in_speech = False
        silence_frames = 0
        speech_frame_count = 0

    def callback(indata, _frames, _time, _status) -> None:
        nonlocal in_speech, silence_frames, speech_frame_count, threshold
        raw = bytes(indata)
        if muted.is_set():
            if in_speech:
                speech_frames.clear()
                in_speech = False
                silence_frames = 0
                speech_frame_count = 0
            return
        rms = pcm16_rms(raw)
        if len(calib_rms) < calib_needed:
            calib_rms.append(rms)
            if len(calib_rms) == calib_needed:
                ambient = sum(calib_rms) / len(calib_rms)
                threshold = max(args.rms_threshold, min(0.08, ambient * 2.8 + 0.005))
                print(
                    f"[VOICE] ALWAYS-ON VAD READY | ambient={ambient:.4f} threshold={threshold:.4f} "
                    f"| silence={args.silence_ms}ms max_chunk={args.max_speech_ms}ms"
                    + (f" | {args.mute_key.upper()}=静音切换" if args.mute_key else ""),
                    flush=True,
                )
            return

        if not in_speech:
            pre_roll.append(raw)
            if rms >= threshold:
                in_speech = True
                speech_frames.extend(pre_roll)
                pre_roll.clear()
                speech_frame_count = 1
                silence_frames = 0
        else:
            speech_frames.append(raw)
            speech_frame_count += 1
            if rms >= threshold * 0.72:
                silence_frames = 0
            else:
                silence_frames += 1
            if silence_frames >= silence_limit or speech_frame_count >= max_speech_frames:
                flush_speech()

    print(
        f"[VOICE] calibrating ambient noise (0.5s)... port=127.0.0.1:{args.port} (no modifier keys, zero focus steal)",
        flush=True,
    )
    try:
        with sounddevice.RawInputStream(
            samplerate=sample_rate,
            channels=1,
            dtype="int16",
            blocksize=blocksize,
            callback=callback,
        ):
            while not stop_event.is_set():
                time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        try:
            utterance_queue.put_nowait(None)
        except queue.Full:
            pass
        worker_thread.join(timeout=1.5)
    return 0


def run_live_ptt(args: argparse.Namespace, controller: PushToTalkController) -> int:
    if os.environ.get("EAGLEHOUND_VOICE_ALLOW_LIVE") != "1":
        raise SystemExit("live mode requires EAGLEHOUND_VOICE_ALLOW_LIVE=1 and explicit manual launch")
    try:
        import keyboard
        import sounddevice
    except ImportError as error:
        raise SystemExit("live PTT mode requires optional keyboard and sounddevice packages") from error
    chunks: list[bytes] = []
    stream_lock = threading.Lock()
    stream = None

    def callback(indata, _frames, _time, _status) -> None:
        with stream_lock:
            chunks.append(bytes(indata))

    def pressed(_event) -> None:
        nonlocal stream
        with stream_lock:
            if stream is not None:
                return
            chunks.clear()
            stream = sounddevice.RawInputStream(
                samplerate=16000, channels=1, dtype="int16", callback=callback
            )
            stream.start()
            controller.press()
            print("[VOICE] recording... (release key to send)", flush=True)

    def released(_event) -> None:
        nonlocal stream
        with stream_lock:
            if stream is None:
                return
            stream.stop()
            stream.close()
            stream = None
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as output:
                path = Path(output.name)
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(b"".join(chunks))
        command = controller.release(path)
        path.unlink(missing_ok=True)
        if command:
            print(
                f"[VOICE] sent={command.text!r} recognition_ms={command.recognition_ms:.1f} loopback_ms={command.loopback_ms:.1f}",
                flush=True,
            )
        else:
            print("[VOICE] discarded (too short, quiet, or empty)", flush=True)

    print(f"[VOICE] manual PTT key={args.key}; no window activation or OS input injection", flush=True)
    keyboard.on_press_key(args.key, pressed)
    keyboard.on_release_key(args.key, released)
    keyboard.wait()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.live:
        if args.model is None or args.tokens is None:
            raise SystemExit("--live requires --model and --tokens")
        print(f"[VOICE] loading SenseVoice model: {args.model} ...", flush=True)
        recognizer = make_sherpa_onnx_recognizer(args.model, args.tokens, language=args.language)
        if recognizer._recognizer is None:
            recognizer._recognizer = recognizer._factory(recognizer.model_path)
        print("[VOICE] ASR model loaded & warmed up.", flush=True)
        sender = LoopbackCommandSender(port=args.port)
        if args.ptt:
            return run_live_ptt(args, PushToTalkController(recognizer, sender, min_hold_ms=args.min_hold_ms, min_chars=args.min_chars))
        return run_live_vad(args, recognizer, sender)
    if args.audio is None:
        raise SystemExit("--audio is required. Live microphone and global hotkeys are intentionally disabled.")
    if not args.audio.is_file():
        raise SystemExit(f"audio fixture does not exist: {args.audio}")
    if args.text is not None:
        recognizer = MockRecognizer(args.text)
        model_label = "mock"
    else:
        if args.model is None or args.tokens is None:
            raise SystemExit("--model and --tokens are required when --text is omitted")
        recognizer = make_sherpa_onnx_recognizer(args.model, args.tokens, language=args.language)
        model_label = str(args.model)
    sender = LoopbackCommandSender(port=args.port)
    controller = PushToTalkController(recognizer, sender, min_hold_ms=args.min_hold_ms, min_chars=args.min_chars)
    controller.press(0.0)
    command = controller.release(args.audio, now=max(args.min_hold_ms / 1000.0, 0.12))
    if command is None:
        print("[VOICE] discarded short, quiet, or empty input")
        return 2
    print(f"[VOICE] model={model_label} recognition_ms={command.recognition_ms:.2f} loopback_ms={command.loopback_ms:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
