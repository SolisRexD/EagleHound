"""Offline timeline diagnostics and annotated frame extraction; never replay input to a device."""

import json
import math
from bisect import bisect_left
from collections import defaultdict
from itertools import pairwise
from pathlib import Path

from .validation import iter_records, media_path, validate_episode


def _images(root, camera, wanted):
    from PIL import Image

    video = root / f"video_{camera}.mp4"
    if video.is_file():
        import av

        with av.open(str(video)) as container:
            for number, frame in enumerate(container.decode(video=0)):
                if number in wanted:
                    yield number, frame.to_image()
                if number == wanted[-1]:
                    break
    else:
        for _, item in iter_records(root / "frames" / "index.jsonl"):
            if item["camera_id"] == camera and item["frame_idx"] in wanted:
                with Image.open(media_path(root, item["path"], "frames")) as image:
                    yield item["frame_idx"], image.convert("RGB")


def _motion(action):
    payload = action["payload"]
    mouse = payload.get("mouse", payload)
    if not isinstance(mouse, dict) or mouse.get("kind") == "wheel":
        return 0, 0
    return tuple(
        value if isinstance(value, (int, float)) else 0
        for value in (mouse.get("dx", 0), mouse.get("dy", 0))
    )


def _annotate(image, frame, actions, calibration):
    from PIL import ImageDraw, ImageFont

    width, height = image.size
    draw = ImageDraw.Draw(image, "RGBA")
    dx = dy = 0
    for action in actions:
        move_x, move_y = _motion(action)
        dx += move_x
        dy += move_y
    center = (width // 2, height // 2)
    scale_x = width / (calibration.get("counts_per_screen_x") or width)
    scale_y = height / (calibration.get("counts_per_screen_y") or height)
    end = (center[0] + dx * scale_x, center[1] + dy * scale_y)
    draw.line((center, end), fill="yellow", width=3)
    draw.ellipse((end[0] - 3, end[1] - 3, end[0] + 3, end[1] + 3), fill="yellow")
    draw.line((center[0] - 7, center[1], center[0] + 7, center[1]), fill="cyan", width=2)
    draw.line((center[0], center[1] - 7, center[0], center[1] + 7), fill="cyan", width=2)
    label = (
        f"#{frame['frame_idx']} t={frame['t_ms']:.2f} PTS={frame['pts_ms']:.2f}ms "
        f"actions={len(actions)} dx={dx:g} dy={dy:g}"
    )
    lines = [label]
    for event in actions[-3:]:
        payload = json.dumps(event["payload"], ensure_ascii=False, separators=(",", ":"))
        delta = event["t_ms"] - frame["t_ms"]
        lines.append(f"{delta:+.2f}ms {event['source']} {event['modality']} {payload[:100]}")
    font_path = Path("C:/Windows/Fonts/msyh.ttc")
    font = (
        ImageFont.truetype(str(font_path), 14) if font_path.exists() else ImageFont.load_default()
    )
    draw.rectangle((0, 0, width, 21 * len(lines) + 4), fill=(0, 0, 0, 185))
    draw.multiline_text((4, 2), "\n".join(lines), font=font, fill="white", spacing=4)


def replay_episode(path, *, camera_id="main", output=None, every=24, limit=12):
    """Check media drift and action sampling distance, optionally write annotated JPEGs."""
    if every < 1 or limit < 1:
        raise ValueError("every and limit must be positive")
    root = Path(path)
    result = validate_episode(root)
    if camera_id not in result["frames"]:
        raise ValueError(f"unknown camera {camera_id}")
    meta = json.loads((root / "meta.json").read_text(encoding="utf-8"))
    period = 1000 / meta["fps"]
    frames = []
    actions = []
    for _, event in iter_records(root / "events.jsonl"):
        if event["type"] == "frame" and event["camera_id"] == camera_id:
            frames.append(event)
        elif event["type"] == "action":
            actions.append(event)
    stamps = [frame["t_ms"] for frame in frames]
    gaps = [right - left for left, right in pairwise(stamps)]
    nearest = defaultdict(list)
    distances = []
    projection = []
    for action in actions:
        stamp = action["t_ms"]
        right = min(bisect_left(stamps, stamp), len(stamps) - 1)
        index = min((max(0, right - 1), right), key=lambda pos: abs(stamp - stamps[pos]))
        nearest[index].append(action)
        distances.append(abs(stamp - stamps[index]))
        projection.append(abs(stamp - stamps[0] - frames[index]["pts_ms"]))
    timing = result["timing"][camera_id]
    offset = timing["audio_start_offset_ms"]
    bound = max(projection) + timing["max_pts_error_ms"] if actions else None
    within = (
        timing["max_clock_drift_ms"] < period
        and (offset is None or abs(offset) < period)
        and (bound is None or bound < period)
        and max(distances, default=0) < period
    )
    result["replay"] = {
        "camera_id": camera_id,
        "nominal_frame_ms": period,
        "max_frame_gap_ms": max(gaps, default=None),
        "gaps_over_1_5_frames": sum(gap > 1.5 * period for gap in gaps),
        "actions": len(actions),
        "p95_nearest_frame_ms": (
            sorted(distances)[math.ceil(0.95 * len(actions)) - 1] if actions else None
        ),
        "max_nearest_frame_ms": max(distances, default=None),
        "action_to_video_upper_bound_ms": bound,
        "within_one_frame": within if gaps else None,
    }
    if output is not None:
        target = Path(output)
        target.mkdir(parents=True, exist_ok=False)
        wanted = range(0, len(frames), every)[:limit]
        written = 0
        for index, image in _images(root, camera_id, wanted):
            _annotate(image, frames[index], nearest[index], meta["mouse_calib"] or {})
            image.save(target / f"{camera_id}_{index:08d}.jpg", quality=94)
            written += 1
        if written != len(wanted):
            raise ValueError(f"decoded {written} of {len(wanted)} requested frames")
        result["replay"]["images"] = written
        result["replay"]["output"] = str(target)
    return result
