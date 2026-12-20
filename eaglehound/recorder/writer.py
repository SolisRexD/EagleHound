"""Thread-safe sensor callbacks and a bounded, asynchronous FlowEpisode writer."""

import json
import math
import sqlite3
import threading
import time
import wave
from collections.abc import AsyncIterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from queue import Full, Queue

from .validation import check


class _Camera:
    def __init__(self, path, event, fps):
        import av

        self.size = (event["width"], event["height"])
        self.start = event["t_ms"]
        self.last_pts = -1
        self.index = 0
        self.previous = None
        self.container = av.open(str(path), mode="w")
        rate = Fraction(str(fps)).limit_denominator(1001)
        self.stream = self.container.add_stream("libx264", rate=rate)
        codec = self.stream.codec_context
        codec.width, codec.height = self.size
        codec.pix_fmt = "yuv420p" if all(dim % 2 == 0 for dim in self.size) else "yuv444p"
        codec.time_base = Fraction(1, 1_000_000)
        codec.gop_size = max(1, round(fps))
        codec.options = {"crf": "19", "preset": "veryfast", "tune": "zerolatency"}

    def encode(self, event, rgb):
        import av
        from PIL import Image, ImageChops, ImageStat

        if (event["width"], event["height"]) != self.size:
            raise ValueError("camera changed resolution within an episode")
        pts = round((event["t_ms"] - self.start) * 1000)
        if pts <= self.last_pts:
            raise ValueError("per-camera timestamps must increase at microsecond precision")
        image = Image.frombytes("RGB", self.size, rgb)
        thumb = image.resize((32, 18)).convert("L")
        if self.previous is not None:
            diff = ImageChops.difference(self.previous, thumb)
            event["diff_score"] = ImageStat.Stat(diff).mean[0] / 255
        self.previous = thumb
        frame = av.VideoFrame.from_image(image)
        frame.pts = pts
        frame.time_base = Fraction(1, 1_000_000)
        self.container.mux(self.stream.encode(frame))
        event.update(frame_idx=self.index, pts_ms=pts / 1000)
        self.index += 1
        self.last_pts = pts

    def close(self):
        try:
            self.container.mux(self.stream.encode())
        finally:
            self.container.close()


class EpisodeWriter:
    """Queue owned snapshots without waiting for encoding; publish meta.json only on success."""

    def __init__(self, path, metadata, queue_size=16):
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=False)
        self._meta = deepcopy(metadata)
        self._pending = Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self._closed = False
        self._aborted = False
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flow-episode-writer")
        self._worker = self._pool.submit(self._write)

    def submit(self, event, *, rgb=None, pcm=None, sample_rate=16000):
        with self._lock:
            if self._closed:
                raise RuntimeError("episode writer closed")
            if self._worker.done():
                self._worker.result()
            try:
                self._pending.put_nowait(
                    (
                        deepcopy(event),
                        bytes(rgb) if rgb is not None else None,
                        bytes(pcm) if pcm is not None else None,
                        sample_rate,
                    )
                )
            except Full as error:
                raise BufferError("episode queue full; sample not recorded") from error

    def close(self, *, abort=False):
        with self._lock:
            if not self._closed:
                self._aborted = abort
                self._closed = True
                while not self._worker.done():
                    try:
                        self._pending.put(None, timeout=0.1)
                        break
                    except Full:
                        continue
        self._pool.shutdown()
        if not abort:
            self._worker.result()

    def _write(self):
        streams = {"camera": [], "audio": False, "action": False, "proprio": False}
        cameras = {}
        utterances = 0
        journal = self.path / ".events.sqlite"
        with closing(sqlite3.connect(journal)) as database:
            database.execute("CREATE TABLE events (stamp REAL, line TEXT)")
            with ExitStack() as resources:
                while (job := self._pending.get()) is not None:
                    event, rgb, pcm, sample_rate = job
                    check("event", event, "event")
                    kind = event["type"]
                    if kind == "frame":
                        name = event["camera_id"]
                        if rgb is None or len(rgb) != event["width"] * event["height"] * 3:
                            raise ValueError("frame requires width * height * 3 RGB bytes")
                        if name not in cameras:
                            if name.casefold() in {key.casefold() for key in cameras}:
                                raise ValueError("case-insensitive camera filename collision")
                            camera = _Camera(
                                self.path / f"video_{name}.mp4", event, self._meta["fps"]
                            )
                            resources.callback(camera.close)
                            cameras[name] = camera
                            streams["camera"].append(name)
                        cameras[name].encode(event, rgb)
                    elif kind == "text" and pcm is not None:
                        event["audio_path"] = f"audio/voice_{utterances}.wav"
                        (self.path / "audio").mkdir(exist_ok=True)
                        with wave.open(str(self.path / event["audio_path"]), "wb") as output:
                            output.setparams((1, 2, sample_rate, 0, "NONE", ""))
                            output.writeframes(pcm)
                        streams["audio"] = True
                        utterances += 1
                    elif kind in ("action", "proprio"):
                        streams[kind] = True
                    line = json.dumps(event, ensure_ascii=False, allow_nan=False)
                    database.execute("INSERT INTO events VALUES (?, ?)", (event["t_ms"], line))
            if self._aborted:
                return
            if not cameras:
                raise ValueError("episode requires at least one camera frame")
            with (self.path / "events.jsonl").open("w", encoding="utf-8") as output:
                for (line,) in database.execute("SELECT line FROM events ORDER BY stamp, rowid"):
                    output.write(line + "\n")
        journal.unlink()
        primary = cameras["main"] if "main" in cameras else next(iter(cameras.values()))
        self._meta.update(streams=streams, resolution=list(primary.size))
        check("meta", self._meta, "meta.json")
        (self.path / "meta.json").write_text(
            json.dumps(self._meta, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )


class RobotStreamRecorder:
    """Push callbacks from a simulator or robot using a common episode clock in milliseconds."""

    def __init__(
        self,
        path,
        *,
        domain,
        body_type="",
        task_prompt="",
        fps=24,
        source_url="",
        license="",
        mouse_calib=None,
        quality_scores=None,
        queue_size=16,
    ):
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("invalid fps")
        metadata = {
            "schema_version": "flow_episode_v1",
            "domain": domain,
            "body_type": body_type,
            "task_prompt": task_prompt,
            "fps": fps,
            "source_url": source_url,
            "license": license,
            "mouse_calib": mouse_calib,
            "quality_scores": {} if quality_scores is None else quality_scores,
        }
        self.writer = EpisodeWriter(path, metadata, queue_size)
        self._start = time.perf_counter_ns()

    def _event(self, kind, t_ms, **fields):
        if t_ms is None:
            t_ms = (time.perf_counter_ns() - self._start) / 1_000_000
        if not math.isfinite(t_ms) or t_ms < 0:
            raise ValueError("invalid episode timestamp")
        return {"type": kind, "t_ms": t_ms, **fields}

    def frame(self, rgb, width, height, *, camera_id="main", t_ms=None):
        event = self._event(
            "frame",
            t_ms,
            camera_id=camera_id,
            width=width,
            height=height,
            frame_idx=0,
            pts_ms=0,
            diff_score=0,
        )
        self.writer.submit(event, rgb=rgb)

    def action(self, modality, payload, *, source, t_ms=None):
        self.writer.submit(
            self._event("action", t_ms, modality=modality, payload=payload, source=source)
        )

    def cmd_vel(self, vx, vy, wz, *, source, t_ms=None):
        self.action("cmd_vel", {"vx": vx, "vy": vy, "wz": wz}, source=source, t_ms=t_ms)

    def proprio(self, state, *, t_ms=None):
        self.writer.submit(self._event("proprio", t_ms, state=state))

    def text(self, text, *, role="user", t_ms=None):
        self.writer.submit(self._event("text", t_ms, role=role, text=text))

    def voice(self, transcript, *, pcm_s16le=None, sample_rate=16000, t_ms=None):
        if pcm_s16le is not None and (not pcm_s16le or len(pcm_s16le) % 2 or sample_rate <= 0):
            raise ValueError("expected mono signed 16-bit little-endian PCM")
        event = self._event("text", t_ms, role="asr", text=transcript)
        self.writer.submit(event, pcm=pcm_s16le, sample_rate=sample_rate)

    def marker(self, tag, note="", *, t_ms=None):
        self.writer.submit(self._event("marker", t_ms, tag=tag, note=note))

    async def consume(self, source: AsyncIterable[dict]):
        """Consume async plugin packets: type plus the keyword arguments of that method."""
        handlers = {
            "frame": self.frame,
            "action": self.action,
            "proprio": self.proprio,
            "text": self.text,
            "marker": self.marker,
            "voice": self.voice,
        }
        async for packet in source:
            values = dict(packet)
            kind = values.pop("type")
            handlers[kind](**values)

    def close(self):
        self.writer.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.writer.close(abort=exc_type is not None)
