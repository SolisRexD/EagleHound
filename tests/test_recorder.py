"""Recorder contract, actual media round trips and controlled synthetic timing faults."""

import asyncio
import json
import shutil
import subprocess
import sys
from threading import Event

import pytest

from eaglehound.recorder import EpisodeWriter, RobotStreamRecorder, replay_episode, validate_episode
from eaglehound.recorder.__main__ import main
from eaglehound.recorder.validation import SCHEMA_PATH, check


def write_lines(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def metadata():
    return {
        "schema_version": "flow_episode_v1",
        "domain": "desktop",
        "body_type": "",
        "task_prompt": "",
        "fps": 24,
        "resolution": [160, 96],
        "streams": {"camera": ["main"], "audio": False, "action": False, "proprio": False},
        "mouse_calib": None,
        "source_url": "",
        "license": "",
        "quality_scores": {},
    }


def frame(index=0):
    return {
        "type": "frame",
        "camera_id": "main",
        "frame_idx": index,
        "t_ms": index * 1000 / 24,
        "pts_ms": index * 1000 / 24,
        "diff_score": 0,
        "width": 160,
        "height": 96,
    }


@pytest.fixture
def schema():
    return pytest.importorskip("jsonschema")


@pytest.fixture
def media(schema):
    if not shutil.which("ffprobe"):
        pytest.skip("requires ffprobe")
    return pytest.importorskip("PIL.Image")


def test_public_schema_shape():
    definitions = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["$defs"]
    assert set(definitions["meta"]["required"]) == set(metadata())
    assert {"frame", "action", "proprio", "text", "marker"} == set(
        definitions["event"]["properties"]["type"]["enum"]
    )


def test_schema_branches_and_required_fields(schema):
    root = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    schema.Draft202012Validator.check_schema(root)
    validator = schema.Draft202012Validator(root)
    validator.validate(metadata())
    validator.validate(frame())
    for key in metadata():
        invalid = metadata()
        del invalid[key]
        with pytest.raises(ValueError, match=key):
            check("meta", invalid, "meta")
    for changes in [{"action": 1}, {"camera": "main"}, {"camera": ["main", "main"]}]:
        invalid = metadata()
        invalid["streams"].update(changes)
        with pytest.raises(ValueError):
            check("meta", invalid, "meta")
    for key in frame():
        invalid = frame()
        del invalid[key]
        with pytest.raises(ValueError, match=key):
            check("event", invalid, "event")


def test_still_index_and_path_safety(tmp_path, media):
    folder = tmp_path / "frames"
    folder.mkdir()
    media.new("RGB", (160, 96), "grey").save(folder / "gui.png")
    (tmp_path / "meta.json").write_text(json.dumps(metadata()), encoding="utf-8")
    write_lines(tmp_path / "events.jsonl", [frame()])
    entry = {"camera_id": "main", "frame_idx": 0, "path": "frames/gui.png", "pts_ms": 0}
    index = folder / "index.jsonl"
    write_lines(index, [entry])
    result = replay_episode(tmp_path, output=tmp_path / "preview")
    assert result["replay"]["images"] == 1
    assert result["replay"]["within_one_frame"] is None
    for changes, message in [
        ({"path": "frames/../meta.json"}, "under frames"),
        ({"pts_ms": 10}, "pts_ms"),
        ({"frame_idx": 1}, "frame_idx"),
        ({"path": "frames/missing.png"}, "missing media"),
    ]:
        write_lines(index, [entry | changes])
        with pytest.raises(ValueError, match=message):
            validate_episode(tmp_path)


def test_event_integrity(tmp_path, schema):
    (tmp_path / "meta.json").write_text(json.dumps(metadata()), encoding="utf-8")
    events = tmp_path / "events.jsonl"
    for event, message in [
        (frame(2), "frame_idx"),
        (frame(1) | {"width": 20}, "resolution"),
        (frame(1) | {"camera_id": "rear"}, "undeclared camera"),
        (frame(1) | {"pts_ms": 0}, "non-increasing"),
        (frame(1) | {"diff_score": float("nan")}, "non-finite"),
        ({"type": "proprio", "t_ms": 0, "state": {}}, "undeclared proprio"),
        ({"type": "marker", "t_ms": 2, "tag": "combat"}, "note"),
        ({"type": "text", "role": "assistant", "t_ms": 0, "text": ""}, "role"),
        (
            {"type": "action", "t_ms": 1, "source": "ai", "payload": {}, "modality": "joint"},
            "source",
        ),
    ]:
        write_lines(events, [frame(), event])
        with pytest.raises(ValueError, match=message):
            validate_episode(tmp_path)
    write_lines(events, [frame(), frame(1), frame(2) | {"t_ms": 3}])
    with pytest.raises(ValueError, match="non-monotonic"):
        validate_episode(tmp_path)
    write_lines(events, [frame()])
    with pytest.raises(ValueError, match="missing video_main"):
        validate_episode(tmp_path)


def test_robot_callbacks_and_async_plugins(tmp_path, media):
    pytest.importorskip("av")
    root = tmp_path / "双相机"
    sensor = {"odom": {"x": 1}, "imu": {"gyro": [0, 0, 0.2]}}

    async def packets():
        yield {"type": "text", "text": "turn left", "t_ms": 0}
        yield {"type": "proprio", "state": sensor, "t_ms": 4}
        yield {"type": "marker", "tag": "human_takeover", "t_ms": 27}

    with RobotStreamRecorder(root, domain="robot_ugv", body_type="mobile", queue_size=32) as rec:
        for index in range(6):
            stamp = 6 + index * 1000 / 24 + (index % 2) * 4.5
            rec.frame(bytes([index * 32]) * 60 * 40 * 3, 60, 40, camera_id="rear", t_ms=stamp)
            rec.frame(bytes([index * 16]) * 160 * 96 * 3, 160, 96, t_ms=stamp + 1)
        rec.cmd_vel(1, 0, 0.2, source="policy", t_ms=18)
        rec.action("joint", {"knee": -0.2}, source="dagger_override", t_ms=27)
        rec.voice("stop", pcm_s16le=bytes(320), t_ms=120)
        asyncio.run(rec.consume(packets()))
        sensor["odom"]["x"] = 5
    result = replay_episode(root, camera_id="rear", output=tmp_path / "rear", every=2)
    assert result["frames"] == {"main": 6, "rear": 6}
    assert result["replay"]["images"] == 3
    assert result["replay"]["within_one_frame"] is True
    assert result["timing"]["main"]["max_clock_drift_ms"] < 0.01
    assert result["timing"]["rear"]["max_pts_error_ms"] < 0.01
    assert json.loads((root / "meta.json").read_text(encoding="utf-8"))["resolution"] == [160, 96]
    events = read_lines(root / "events.jsonl")
    assert events[0]["text"] == "turn left"
    assert events[1]["state"]["odom"]["x"] == 1
    assert next(event for event in events if event["type"] == "action")["payload"]["wz"] == 0.2
    assert any(event.get("diff_score", 0) > 0 for event in events)
    assert not (root / ".events.sqlite").exists()
    (root / "audio" / "voice_0.wav").unlink()
    with pytest.raises(ValueError, match="missing media"):
        validate_episode(root)


def test_queue_backpressure_and_close(tmp_path, monkeypatch):
    release = Event()
    monkeypatch.setattr(EpisodeWriter, "_write", lambda self: release.wait(3))
    writer = EpisodeWriter(tmp_path / "bounded", {}, queue_size=1)
    try:
        writer.submit(frame())
        with pytest.raises(BufferError, match="queue full"):
            writer.submit(frame(1))
    finally:
        release.set()
        writer.close()
    with pytest.raises(RuntimeError, match="closed"):
        writer.submit(frame(2))


def test_invalid_setup_and_abort(tmp_path):
    with pytest.raises(ValueError, match="fps"):
        RobotStreamRecorder(tmp_path / "bad", domain="sim", fps=0)
    with pytest.raises(FileExistsError):
        RobotStreamRecorder(tmp_path, domain="sim")
    path = tmp_path / "aborted"
    with (
        pytest.raises(ValueError, match="timestamp"),
        RobotStreamRecorder(path, domain="sim") as rec,
    ):
        rec.text("halt", t_ms=-2)
    assert not (path / "meta.json").exists()


def test_encoder_error_propagates(tmp_path, schema):
    path = tmp_path / "invalid"
    with (
        pytest.raises(ValueError, match="RGB bytes"),
        RobotStreamRecorder(path, domain="sim") as rec,
    ):
        rec.frame(b"short", 40, 20)
    assert not (path / "meta.json").exists()


def test_audio_video_alignment_and_cli(tmp_path, media, monkeypatch, capsys):
    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x96:r=24:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:duration=1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(tmp_path / "video_main.mp4"),
        ],
        check=True,
    )
    meta = metadata()
    meta["streams"].update(audio=True, action=True)
    (tmp_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    events = tmp_path / "events.jsonl"
    rows = []
    for index in range(24):
        sample = frame(index)
        rows.append(sample)
        rows.append(
            {
                "type": "action",
                "modality": "kbd_mouse",
                "payload": {"dx": 18, "dy": -5},
                "source": "human",
                "t_ms": sample["t_ms"] + 12,
            }
        )
    write_lines(events, rows)
    monkeypatch.setattr(sys, "argv", ["recorder", "validate", str(tmp_path)])
    main()
    timing = json.loads(capsys.readouterr().out)["timing"]["main"]
    assert abs(timing["audio_start_offset_ms"]) < 1
    assert timing["max_clock_drift_ms"] < 0.01
    args = ["recorder", "replay", str(tmp_path), "--require-aligned"]
    monkeypatch.setattr(sys, "argv", args)
    main()
    report = json.loads(capsys.readouterr().out)["replay"]
    assert report["max_nearest_frame_ms"] == pytest.approx(12)
    assert report["action_to_video_upper_bound_ms"] < 13
    assert report["within_one_frame"] is True
    rows[-2]["t_ms"] += 15
    rows[-1]["t_ms"] += 33
    write_lines(events, rows)
    tail = replay_episode(tmp_path)["replay"]
    assert tail["max_nearest_frame_ms"] == pytest.approx(30)
    assert tail["action_to_video_upper_bound_ms"] >= 45
    assert tail["within_one_frame"] is False
    rows[-2]["t_ms"] -= 15
    rows[-1]["t_ms"] -= 33
    for row in rows[24:]:
        row["t_ms"] += 85
    write_lines(events, rows)
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    report = json.loads(capsys.readouterr().out)["replay"]
    assert report["gaps_over_1_5_frames"] == 1
    assert report["within_one_frame"] is False
    rows[4]["pts_ms"] += 7
    write_lines(events, rows)
    with pytest.raises(ValueError, match="does not match media"):
        validate_episode(tmp_path)
    write_lines(events, rows[:-2])
    with pytest.raises(ValueError, match="video packets"):
        validate_episode(tmp_path)
