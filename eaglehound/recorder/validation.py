"""FlowEpisode v1: schema checks plus cross-file and presentation timeline checks."""

import json
import math
import subprocess
import wave
from collections import Counter
from functools import cache
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("flow_episode.schema.json")


@cache
def _validator(kind):
    try:
        from jsonschema import Draft202012Validator
    except ImportError as error:
        raise RuntimeError(
            "validation requires jsonschema: uv run --with jsonschema ..."
        ) from error

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator({"$defs": schema["$defs"], "$ref": f"#/$defs/{kind}"})


def check(kind, record, location):
    problem = next(_validator(kind).iter_errors(record), None)
    if problem:
        if problem.context and isinstance(record, dict):
            for detail in problem.context:
                branch = problem.schema["oneOf"][detail.schema_path[0]]
                if branch["properties"]["type"]["const"] == record.get("type"):
                    problem = detail
                    break
        raise ValueError(f"{location} {problem.json_path}: {problem.message}")


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"non-finite number {value}")
    return number


def _parse(raw, location):
    try:
        return json.loads(raw, parse_float=_finite, parse_constant=_finite)
    except ValueError as error:
        raise ValueError(f"{location}: {error}") from error


def iter_records(path):
    with path.open(encoding="utf-8") as stream:
        for number, raw in enumerate(stream, 1):
            location = f"{path.name}:{number}"
            yield location, _parse(raw, location)


def media_path(root, relative, folder):
    if not isinstance(relative, str) or Path(relative).anchor:
        raise ValueError(f"media path must be relative: {relative}")
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve() / folder):
        raise ValueError(f"media path must be under {folder}/: {relative}")
    if not target.is_file():
        raise ValueError(f"missing media: {relative}")
    return target


def _probe(path, *options):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", *options, str(path)],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode or result.stderr:
        raise ValueError(f"{path.name}: {result.stderr.strip() or 'ffprobe failed'}")
    return result.stdout


def _streams(path):
    return json.loads(
        _probe(
            path,
            "-show_entries",
            "stream=codec_type,codec_name,width,height,start_time",
            "-of",
            "json",
        )
    )["streams"]


def _check_size(path, stream, frame):
    if (stream["width"], stream["height"]) != (frame["width"], frame["height"]):
        raise ValueError(f"{path.name}: media dimensions do not match frame {frame['frame_idx']}")


def _video(path, frames):
    streams = _streams(path)
    video = next((item for item in streams if item["codec_type"] == "video"), None)
    if not video or video["codec_name"] not in ("h264", "hevc"):
        raise ValueError(f"{path.name}: expected H.264 or HEVC video")
    packets = _probe(
        path, "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0"
    )
    times = sorted(_finite(row.split(",")[0]) * 1000 for row in packets.splitlines() if row)
    if len(times) != len(frames):
        raise ValueError(f"{path.name}: {len(times)} video packets for {len(frames)} frame events")
    for frame, actual in zip(frames, times, strict=True):
        _check_size(path, video, frame)
        if abs(actual - times[0] - frame["pts_ms"]) > 1:
            raise ValueError(
                f"{path.name}: frame {frame['frame_idx']} pts_ms={frame['pts_ms']} "
                f"does not match media {actual - times[0]:.3f}"
            )
        frame["media_ms"] = actual - times[0]
    audio = next((item for item in streams if item["codec_type"] == "audio"), None)
    offset = None
    if audio and "start_time" in audio:
        offset = _finite(audio["start_time"]) * 1000 - times[0]
    return bool(audio), offset


def _images(root, cameras):
    index = root / "frames" / "index.jsonl"
    counts = Counter()
    if index.exists():
        for location, item in iter_records(index):
            check("index", item, location)
            camera = item["camera_id"]
            number = item["frame_idx"]
            if number != counts[camera] or number >= len(cameras.get(camera, [])):
                raise ValueError(f"{location}: invalid camera or frame_idx")
            frame = cameras[camera][number]
            if item["pts_ms"] != frame["pts_ms"]:
                raise ValueError(f"{location}: pts_ms differs from event")
            path = media_path(root, item["path"], "frames")
            video = next((item for item in _streams(path) if item["codec_type"] == "video"), None)
            if not video:
                raise ValueError(f"{location}: no image stream")
            _check_size(path, video, frame)
            counts[camera] += 1
            frame["media_ms"] = item["pts_ms"]
    return counts


def _voice(root, relative):
    path = media_path(root, relative, "audio")
    try:
        with wave.open(str(path), "rb") as clip:
            if not clip.getnframes() or clip.getnchannels() != 1 or clip.getsampwidth() != 2:
                raise ValueError(f"{relative}: expected non-empty PCM16 mono")
    except (wave.Error, EOFError) as error:
        raise ValueError(f"{relative}: invalid WAV") from error


def validate_episode(path):
    """Validate one directory. Raise on the first violation; return counts on success."""
    root = Path(path)
    meta = _parse((root / "meta.json").read_text(encoding="utf-8"), "meta.json")
    check("meta", meta, "meta.json")
    streams = meta["streams"]
    cameras = {camera: [] for camera in streams["camera"]}
    primary = "main" if "main" in cameras else next(iter(cameras))
    counts = Counter()
    previous = -1
    has_audio = False
    for location, event in iter_records(root / "events.jsonl"):
        check("event", event, location)
        if event["t_ms"] < previous:
            raise ValueError(f"{location}: non-monotonic t_ms")
        previous = event["t_ms"]
        kind = event["type"]
        counts[kind] += 1
        if kind in ("action", "proprio") and not streams[kind]:
            raise ValueError(f"{location}: undeclared {kind} stream")
        if kind == "text" and "audio_path" in event:
            if not streams["audio"]:
                raise ValueError(f"{location}: undeclared audio stream")
            _voice(root, event["audio_path"])
            has_audio = True
        if kind != "frame":
            continue
        camera = event["camera_id"]
        if camera not in cameras:
            raise ValueError(f"{location}: undeclared camera {camera}")
        frames = cameras[camera]
        if event["frame_idx"] != len(frames):
            raise ValueError(f"{location}: expected {camera} frame_idx {len(frames)}")
        if frames and event["pts_ms"] <= frames[-1]["pts_ms"]:
            raise ValueError(f"{location}: non-increasing camera pts_ms")
        if camera == primary and [event["width"], event["height"]] != meta["resolution"]:
            raise ValueError(f"{location}: dimensions differ from meta.resolution")
        frames.append(event)
    images = _images(root, cameras)
    timing = {}
    for camera, frames in cameras.items():
        if not frames:
            raise ValueError(f"no frames for camera {camera}")
        video = root / f"video_{camera}.mp4"
        audio_offset = None
        if images[camera]:
            if images[camera] != len(frames) or video.exists():
                raise ValueError(f"{camera}: incomplete or ambiguous image index")
        elif video.is_file():
            embedded, audio_offset = _video(video, frames)
            has_audio |= embedded
        else:
            raise ValueError(f"missing {video.name} or frames/index.jsonl for {camera}")
        start = frames[0]["t_ms"]
        timing[camera] = {
            "max_clock_drift_ms": max(
                abs(item["t_ms"] - start - item["media_ms"]) for item in frames
            ),
            "max_pts_error_ms": max(abs(item["pts_ms"] - item["media_ms"]) for item in frames),
            "audio_start_offset_ms": audio_offset,
        }
    if streams["audio"] and not has_audio:
        raise ValueError("declared audio stream missing from video and voice clips")
    return {
        "events": dict(counts),
        "frames": {camera: len(frames) for camera, frames in cameras.items()},
        "timing": timing,
        "last_event_ms": previous,
    }
