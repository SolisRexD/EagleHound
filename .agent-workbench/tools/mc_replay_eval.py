"""Package a fixed Minecraft VPT replay or run the resulting self-contained mc28.pyz."""

import argparse
import json
import math
import os
import re
import statistics
import subprocess
import sys
import threading
import tomllib
from collections import Counter
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from time import perf_counter, sleep
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from PIL import Image

V1 = "878b1d3539e69bf8f2fd1bfc214f0867c269677100ec31a6ef6394084aee9ac5"
V2 = "35c83bf8e0a8295841a49ef636cf65b6810120df300d1aced50d254fd3f597fd"
PROFILE = Path("profiles/minecraft_nav")
WIDTH, HEIGHT = 1024, 576
HZ, FPS, SEGMENT, COUNT = 3, 20, 100, 500
CONTEXT, KEEP, ACTION_KEEP, MAX_NEW = 65536, 32, 6, 96
DIRECTIONS = ("forward", "stop", "left", "right", "mine")
GROUPS = ("vision", "linked")
TURN = 16


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def read(path):
    return json.loads(path.read_bytes())


def tick_at(clip, offset):
    return clip["start_tick"] + offset * FPS // HZ


def verify_sources(data, benchmarks, clips):
    first = benchmarks / "eval_suite.json"
    second = benchmarks / "eval_suite_v2.json"
    require(digest(first) == V1 and digest(second) == V2, "frozen benchmark changed")
    frozen = set()
    for item in read(first)["items"]:
        hashes = item["source"]["sha256"]
        frozen.update(hashes.values() if isinstance(hashes, dict) else [hashes])
    suite = read(second)
    require(
        len(frozen) == 82 and frozen == set(suite["holdout_sha256"]) and suite["v1_sha256"] == V1,
        "inconsistent holdouts",
    )
    pilot = data / "features_pilot"
    ledger = pilot / "scale_v2/sources.json"
    windows = pilot / "scale_v2/supervision.json"
    catalog, supervision = read(ledger), read(windows)
    require(
        catalog["v1_sha256"] == V1
        and catalog["v2_sha256"] == V2
        and digest(ledger) == supervision["audit_sha256"],
        "pilot ledger mismatch",
    )
    blocked = frozen | set(catalog["extra_exclusions"])
    for prior in read(pilot / "longtest_vpt.json")["clips"]:
        blocked.update([prior["sha256"], prior["action_sha256"]])
    audit = read(data / "manifests/expansion.audit.json")["accepted"].values()
    accepted = {row["sha256"]: row for row in audit if row["stratum"] == "10"}
    approved = {
        row["source_sha256"]: row
        for row in catalog["sources"]
        if row["domain"] == "vpt" and row["source_task"] == "10.0"
    }
    require(
        len({clip["video_sha256"] for clip in clips}) == COUNT // SEGMENT == len(clips),
        "need five distinct recordings",
    )
    records = []
    for clip in clips:
        checksum = clip["video_sha256"]
        record, origin = accepted[checksum], approved[checksum]
        video, actions = Path(record["video"]), Path(record["actions"])
        require(
            record["task"] == "10.0"
            and record["fps"] == FPS
            and record["resolution"] == [640, 360]
            and record["terminal_frames"] == 1
            and video.with_suffix(".jsonl") == actions
            and video.stem == origin["source_id"]
            and video.resolve().is_relative_to((data / "raw/vpt/data/10.0").resolve()),
            f"invalid VPT pair: {checksum}",
        )
        pair = {checksum, record["action_sha256"], video.stem}
        require(
            pair.isdisjoint(blocked)
            and digest(video) == checksum
            and digest(actions) == record["action_sha256"] == origin["actions_sha256"],
            f"excluded or altered source: {checksum}",
        )
        blocked.update(pair)
        for window in supervision["windows"]:
            labels = window["labels"]
            if labels["source_sha256"] != checksum:
                continue
            times = window["pts_ms"] + [entry["t_ms"] for entry in labels["action_chunk"]]
            require(
                max(times) < tick_at(clip, 0) * 50 or min(times) >= tick_at(clip, SEGMENT) * 50,
                f"overlapping pilot window: {labels['window_id']}",
            )
        records.append(record)
    return records, {"v1": V1, "v2": V2, "holdouts": len(frozen), "pilot": digest(windows)}


def human_ticks(record, clip):
    start, end = tick_at(clip, 0), tick_at(clip, SEGMENT)
    ticks = []
    with Path(record["actions"]).open("rb") as stream:
        count = 0
        for number, line in enumerate(stream):
            count += 1
            row = json.loads(line)
            require(row["tick"] == number, "discontinuous VPT ticks")
            if start <= number < end:
                require(not row["isGuiOpen"], f"unexpected GUI at tick {number}")
                mouse = row["mouse"]
                ticks.append(
                    {
                        "tick": number,
                        "keys": row["keyboard"]["keys"],
                        "buttons": mouse["buttons"],
                        "dx": mouse["dx"],
                        "dy": mouse["dy"],
                        "wheel": mouse["dwheel"],
                    }
                )
    require(
        count == record["actions_count"] == record["frames"] - 1 and len(ticks) == end - start,
        "truncated VPT source",
    )
    return ticks


def frames(video, clip):
    trim = f"trim=start_frame={tick_at(clip, 0)}:end_frame={tick_at(clip, SEGMENT - 1) + 1}"
    select = (
        "select='" + "+".join(f"eq(mod(n,20),{offset * FPS // HZ})" for offset in range(HZ)) + "'"
    )
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-hwaccel",
        "none",
        "-threads",
        "4",
        "-i",
        video,
        "-an",
        "-vf",
        f"{trim},{select},scale={WIDTH}:{HEIGHT}:flags=bicubic",
        "-fps_mode",
        "passthrough",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        for offset in range(SEGMENT):
            pixels = process.stdout.read(WIDTH * HEIGHT * 3)
            require(len(pixels) == WIDTH * HEIGHT * 3, f"short RGB frame {offset}")
            yield pixels
        require(
            not process.stdout.read(1) and process.wait() == 0, "FFmpeg frame count/decode error"
        )


def prepare(args):
    root = Path(__file__).resolve().parents[2] / PROFILE
    clips = read(root / "replay.json")["clips"]
    records, provenance = verify_sources(args.data, args.benchmarks, clips)
    provenance["ffmpeg"] = subprocess.check_output(["ffmpeg", "-version"], text=True).splitlines()[
        0
    ]
    args.out.mkdir(parents=True, exist_ok=True)
    bundle = args.out / "mc28.pyz"
    with ZipFile(bundle, "x") as archive:
        archive.writestr(ZipInfo("__main__.py"), Path(__file__).read_bytes())
        for name in ("profile.toml", "manual.md", "schema.json", "replay.json"):
            archive.writestr(ZipInfo((PROFILE / name).as_posix()), (root / name).read_bytes())
        rows = []
        for scene, (clip, record) in enumerate(zip(clips, records, strict=True)):
            ticks = human_ticks(record, clip)
            for offset, pixels in enumerate(frames(record["video"], clip)):
                index = len(rows) + 1
                start, end = tick_at(clip, offset), tick_at(clip, offset + 1)
                stop = end - clip["start_tick"]
                image = BytesIO()
                Image.frombytes("RGB", (WIDTH, HEIGHT), pixels).save(image, "PNG", compress_level=1)
                archive.writestr(ZipInfo(f"frames/{index:04}.png"), image.getvalue())
                rows.append(
                    {
                        "index": index,
                        "scene": scene,
                        "tick": start,
                        "sha256": sha256(pixels).hexdigest(),
                        "ticks": ticks[start - clip["start_tick"] : stop],
                    }
                )
            print(f"scene={scene + 1} frames={len(rows)}", flush=True)
        provenance["pairs"] = [[record["sha256"], record["action_sha256"]] for record in records]
        archive.writestr(ZipInfo("provenance.json"), encode(provenance))
        archive.writestr(ZipInfo("human.json"), encode(rows), compress_type=ZIP_DEFLATED)
    print(f"{digest(bundle)}  {bundle}")


def primary(move, horizontal, mine):
    if mine:
        return "mine"
    if abs(horizontal) >= TURN:
        return "right" if horizontal > 0 else "left"
    if "fwd" in move:
        return "forward"
    return "other" if move else "stop"


def human_action(ticks):
    held = Counter(key for tick in ticks for key in tick["keys"])
    movement = {"w": "fwd", "a": "left", "s": "back", "d": "right"}
    move = [name for key, name in movement.items() if held["key.keyboard." + key] * 2 > len(ticks)]
    horizontal = sum(tick["dx"] for tick in ticks)
    mine = sum(0 in tick["buttons"] for tick in ticks) * 2 > len(ticks)
    return primary(move, horizontal, mine)


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON field")
    return result


def parse_action(text, schema):
    value, end = json.JSONDecoder(object_pairs_hook=unique_fields).raw_decode(text.strip())
    require(text.strip()[end:].strip() in ("", "<|im_end|>", "<|endoftext|>"), "trailing output")

    def matches(rule, item):
        if "$ref" in rule:
            return matches(schema["$defs"][rule["$ref"].split("/")[-1]], item)
        if "const" in rule:
            return item == rule["const"]
        if "enum" in rule:
            return item in rule["enum"]
        if rule["type"] == "object":
            return (
                isinstance(item, dict)
                and item.keys() == set(rule["required"])
                and all(matches(rule["properties"][key], val) for key, val in item.items())
            )
        if rule["type"] == "number":
            return type(item) in (int, float) and rule["minimum"] <= item <= rule["maximum"]
        if rule["type"] == "string":
            return isinstance(item, str) and rule["minLength"] <= len(item) <= rule["maxLength"]
        if rule["type"] == "array":
            return (
                isinstance(item, list)
                and rule["minItems"] <= len(item) <= rule["maxItems"]
                and all(matches(rule["items"], entry) for entry in item)
            )
        raise ValueError(f"unsupported minecraft_nav rule: {rule}")

    require(sum(matches(rule, value) for rule in schema["oneOf"]) == 1, f"invalid action: {text!r}")
    return value


def features(action, mouse):
    held = action.get("hold", [])
    tap = next(iter(action.get("tap", [])), "")
    move = [key for key in held if key in ("fwd", "back", "left", "right")]
    jump = "jump" in held or tap == "jump"
    button = action.get("mb", "N")
    interaction = button if button != "N" else action.get("click", tap if tap != "jump" else "")
    horizontal = (
        action.get("rx", 0) * mouse["counts_per_screen_x"]
        + action.get("yaw", 0) * mouse["yaw_counts_per_sec"] / HZ
    )
    vertical = (
        action.get("ry", 0) * mouse["counts_per_screen_y"]
        + action.get("pitch", 0) * mouse["pitch_counts_per_sec"] / HZ
    )
    axes = tuple((value >= TURN) - (value <= -TURN) for value in (horizontal, vertical))
    return {
        "move": bool(move or jump),
        "camera": any(axes),
        "interact": bool(interaction),
        "primary": primary(move, horizontal, button == "L"),
        "label": encode([held, jump, *axes, interaction]),
    }


class Replay:
    def __init__(self, archive, bench):
        self.archive = archive
        self.bench = bench

        def profile_file(name):
            return archive.read((PROFILE / name).as_posix()).decode("utf-8")

        profile = tomllib.loads(profile_file("profile.toml"))
        replay = json.loads(profile_file("replay.json"))
        self.mouse = profile["mouse"]
        self.grammar = json.loads(profile_file(profile["schema_file"]))
        self.schema = self.grammar["schema"]
        self.manual = profile_file(profile["manual_file"])
        self.system = (
            "<|im_start|>system\n"
            + self.manual
            + "\n"
            + replay["instruction"]
            + "<|im_end|>"
            + bench.memory.OPEN
        )
        self.clips = replay["clips"]
        self.provenance = json.loads(archive.read("provenance.json"))
        self.rows = json.loads(archive.read("human.json"))
        require(
            profile["name"] == "minecraft_nav"
            and profile["inference"]["action_keep"] == ACTION_KEEP
            and profile["inference"]["vision_keep"] == KEEP
            and profile["inference"]["memory_write_hz"] == HZ
            and self.provenance["v1"] == V1
            and self.provenance["v2"] == V2
            and self.provenance["holdouts"] == 82
            and len(self.rows) == COUNT
            and [pair[0] for pair in self.provenance["pairs"]]
            == [clip["video_sha256"] for clip in self.clips],
            "wrong replay profile or provenance",
        )
        require(
            (bench.WIDTH, bench.HEIGHT, bench.HZ, bench.WINDOW, bench.THRESHOLD)
            == (WIDTH, HEIGHT, HZ, 3, 32),
            "incompatible Basalt benchmark",
        )
        previous = None
        for ordinal, row in enumerate(self.rows):
            scene, offset = divmod(ordinal, SEGMENT)
            clip = self.clips[scene]
            first, end = tick_at(clip, offset), tick_at(clip, offset + 1)
            require(
                (row["index"], row["scene"], row["tick"]) == (ordinal + 1, scene, first)
                and [tick["tick"] for tick in row["ticks"]] == list(range(first, end)),
                f"VPT alignment error at {ordinal + 1}",
            )
            row["human"] = human_action(row["ticks"])
            current = bench.thumbnail(self.rgb(ordinal + 1))
            row["delta"] = bench.frame_delta(previous, current)
            previous = current

    def rgb(self, index):
        with Image.open(BytesIO(self.archive.read(f"frames/{index:04}.png"))) as image:
            require(image.size == (WIDTH, HEIGHT) and image.mode == "RGB", "unexpected RGB format")
            pixels = image.tobytes()
        require(
            sha256(pixels).hexdigest() == self.rows[index - 1]["sha256"], f"RGB mismatch at {index}"
        )
        return pixels

    def goal(self, index):
        scene, offset = divmod(index - 1, SEGMENT)
        prefix = "新场景。" if not offset else ""
        return prefix + "当前目标：" + self.clips[scene]["goal"] + "\n"


def fraction(hits, total):
    return {"hits": hits, "total": total, "rate": hits / total if total else None}


def score(replay, predictions):
    require(len(predictions) == COUNT, "not a complete 500-turn group")
    actions = [features(action, replay.mouse) for action in predictions]
    labels = [item["label"] for item in actions]
    stats = replay.bench.distribution(labels)
    stats.update(replay.bench.responses(labels, [row["delta"] for row in replay.rows]))
    boundaries = range(SEGMENT, COUNT, SEGMENT)
    switches = [
        any(label != labels[start - 1] for label in labels[start : start + 3])
        for start in boundaries
    ]
    stats["scene_switches"] = dict(**fraction(sum(switches), len(switches)), responses=switches)
    fields = ("move", "camera", "interact")
    stats["effective"] = {
        key: fraction(sum(item[key] for item in actions), COUNT) for key in fields
    }
    stats["effective"]["any"] = fraction(
        sum(any(item[key] for key in fields) for item in actions), COUNT
    )
    matrix = {name: Counter() for name in (*DIRECTIONS, "other")}
    for row, action in zip(replay.rows, actions, strict=True):
        matrix[row["human"]][action["primary"]] += 1
    per_class = {
        name: fraction(matrix[name][name], sum(matrix[name].values())) for name in DIRECTIONS
    }
    correct = sum(item["hits"] for item in per_class.values())
    eligible = sum(item["total"] for item in per_class.values())
    stats["direction"] = dict(
        **fraction(correct, eligible),
        all_turns=fraction(correct, COUNT),
        macro_recall=statistics.mean(item["rate"] for item in per_class.values() if item["total"]),
        per_class=per_class,
        confusion=matrix,
    )
    stats["per_100"] = []
    for start in range(0, COUNT, SEGMENT):
        end = start + SEGMENT
        matches = [
            item["primary"] == row["human"]
            for item, row in zip(actions[start:end], replay.rows[start:end], strict=True)
            if row["human"] in DIRECTIONS
        ]
        stats["per_100"].append(
            dict(
                first=start + 1,
                direction=fraction(sum(matches), len(matches)),
                **replay.bench.distribution(labels[start:end]),
            )
        )
    return stats


def check(replay):
    examples = re.findall(r"```jsonl?\s*(.*?)```", replay.manual, re.DOTALL)
    require(examples, "no minecraft_nav examples")
    for block in examples:
        for line in block.strip().splitlines():
            parse_action(line, replay.schema)
    for text in (
        '{"step":"走","view":"normal","hold":["w"],"rx":0,"ry":0}',
        '{"step":"走","view":"normal","hold":[],"rx":false,"ry":0}',
        '{"step":"走","view":"normal","mb":"L","mb":"R"}',
        '{"step":"走","view":"normal","mb":"L"} extra',
    ):
        try:
            parse_action(text, replay.schema)
        except ValueError:
            continue
        raise ValueError(f"invalid output accepted: {text}")
    controls = {
        "stop": {"hold": [], "rx": 0, "ry": 0},
        "forward": {"hold": ["fwd"], "rx": 0, "ry": 0},
        "left": {"yaw": -0.5, "pitch": 0},
        "right": {"hold": [], "rx": 0.1, "ry": 0},
        "mine": {"mb": "L"},
        "other": {"hold": ["left"], "rx": 0, "ry": 0},
    }
    actions = {
        key: parse_action(encode(dict(step="测试", view="normal", **value)), replay.schema)
        for key, value in controls.items()
    }
    require(
        all(features(value, replay.mouse)["primary"] == key for key, value in actions.items()),
        "direction mapping failed",
    )
    for held, buttons, delta, expected in (
        (["key.keyboard.w"], [0], -TURN, "mine"),
        (["key.keyboard.w"], [], -TURN, "left"),
        (["key.keyboard.w"], [], TURN, "right"),
        (["key.keyboard.w"], [], TURN - 1, "forward"),
        (["key.keyboard.a"], [], 0, "other"),
        ([], [], 0, "stop"),
    ):
        ticks = [
            {"buttons": buttons, "keys": held, "dx": delta if offset == 0 else 0}
            for offset in range(6)
        ]
        require(human_action(ticks) == expected, f"bad VPT mapping: {expected}")
    truth = Counter(row["human"] for row in replay.rows)
    oracle = score(replay, [actions[row["human"]] for row in replay.rows])
    idle = score(replay, [actions["stop"]] * COUNT)
    require(
        set(DIRECTIONS) <= truth.keys()
        and oracle["direction"]["rate"] == 1
        and idle["longest"] == COUNT
        and idle["direction"]["hits"] == truth["stop"]
        and idle["effective"]["any"]["hits"] == idle["cuts"]["hits"] == 0
        and idle["cuts"]["total"] > 0,
        "offline scorer check failed",
    )
    print(
        encode(
            {
                "check": "CPU only",
                "frames": COUNT,
                "unique_rgb": len({row["sha256"] for row in replay.rows}),
                "vpt_ticks": sum(len(row["ticks"]) for row in replay.rows),
                "human": truth,
                "cut_count": idle["cuts"]["total"],
                "quiet_count": idle["quiet"]["total"],
                "holdouts": replay.provenance["holdouts"],
            }
        )
    )


def decide(client, tokenizer, bench, image, sequence):
    client.frame_send(image, WIDTH, HEIGHT, "", fmt=42)
    client.frame_send(b"", 1, 1, bench.memory.stream.FRAME_CLOSE, fmt=44)
    packet = client.step_line()
    require(
        len(packet) == 13
        and packet[:2] == ["SESS_FRAME_OK", "0"]
        and int(packet[3]) == 224
        and int(packet[5]) == int(packet[6]) == sequence,
        f"unexpected dual-GPU A2 packet: {packet}",
    )
    client.step_send(MAX_NEW, temperature=0)
    tokens = []
    while True:
        fields = client.step_line()
        if fields[0] == "SESS_DONE":
            break
        require(fields[0] == "T", f"unexpected token: {fields}")
        tokens.append(int(fields[1]))
    text = tokenizer.decode(tokens)
    require(fields[6] == "stop" and tokens, f"incomplete action: {fields} {text!r}")
    return {
        "seq": sequence,
        "history_rows": int(packet[7]),
        "media": float(packet[4]),
        "age": float(packet[8]),
        "wait": float(packet[9]),
        "xfer": float(packet[11]),
        "transport": packet[12],
        "gen": int(fields[2]),
        "prompt": int(fields[3]),
        "pp": float(fields[4]),
        "dec": float(fields[5]),
        "reused": int(fields[9]),
        "offloaded": int(fields[16]),
        "text": text,
    }


def measure(engine, replay, group, watermark, output):
    bench = replay.bench
    client = bench.SessClient(engine.p.stdin, threading.Lock(), engine.p.stdout.readline)
    root = client.start(replay.system, replay.grammar, max_new=1)
    linked = group == "linked"
    try:
        require(
            root > 0
            and {"evict_vision", "evict_actions", "soft_reset"} <= set(client.capabilities),
            f"missing root or eviction capabilities: {root} {client.capabilities}",
        )
        position = root
        sequence = 0
        next_frame = perf_counter()
        for index in range(1, COUNT + 1):
            pixels = replay.rgb(index)
            image = bench.bmp(pixels)
            goal = replay.goal(index)
            texts = bench.memory.OPEN + goal + bench.memory.stream.FRAME_CLOSE
            reserve = 224 + len(texts.encode()) + MAX_NEW + 128
            reset = position + reserve >= watermark
            require(root + reserve < watermark, "root exceeds watermark budget")
            sleep(max(0, next_frame - perf_counter()))
            begin = perf_counter()
            next_frame = begin + 1 / HZ
            if index == 1 or reset:
                anchor, _ = client.soft_reset(bench.memory.OPEN, plain=False)
                require(anchor == root, "lost root during soft reset")
                sequence = 0
                retained_actions = 0
            else:
                client.user(bench.memory.OPEN, plain=False)
            client.user(goal, plain=True)
            sequence += 1
            row = decide(client, engine.tok, bench, image, sequence)
            row.update(
                index=index,
                group=group,
                wall=(perf_counter() - begin) * 1000,
                sha256=sha256(pixels).hexdigest(),
                root=root,
                reserve=reserve,
                reset=reset,
            )
            require(
                row["reused"] == (root if sequence == 1 else position - 1),
                f"unexpected KV replay: {row}",
            )
            action = parse_action(row["text"], replay.schema)
            monitor = sequence in (1, KEEP + 1) or index % SEGMENT == 0
            if monitor:
                before = bench.memory.sample(client)
            start = perf_counter()
            result = client.evict_vision(KEEP, True, action_keep=ACTION_KEEP if linked else None)
            retained, evicted, position, dead = result[:4]
            active, dropped, masked = result[4:] if linked else (None, 0, 0)
            row.update(
                evict_ms=(perf_counter() - start) * 1000,
                pos=position,
                dead=dead,
                retained=retained,
                evicted=evicted,
                actions_retained=active,
                actions_evicted=dropped,
                action_dead_blocks=masked,
            )
            require(
                position < watermark and retained == min(sequence, KEEP),
                f"watermark or visual retention failure: {row}",
            )
            if linked:
                require(
                    active + dropped == retained_actions + 1
                    and active >= min(sequence, ACTION_KEEP)
                    and (sequence < KEEP or active == ACTION_KEEP),
                    f"action accounting mismatch: {row}",
                )
                retained_actions = active
            if monitor:
                after = bench.memory.sample(client)
                require(
                    before["digest"] == after["digest"]
                    and before["norms"] == after["norms"]
                    and after["dead"] == dead,
                    f"GDN or mask mismatch at {index}",
                )
                row.update(
                    state=after, fingerprint_before=before["digest"], vram=bench.memory.gpu_memory()
                )
                print(group, index, position, masked, row["vram"], flush=True)
            truth = replay.rows[index - 1]
            row.update(
                action=action,
                predicted=features(action, replay.mouse)["primary"],
                human=truth["human"],
                delta=truth["delta"],
                tick=truth["tick"],
                scene=truth["scene"],
            )
            output.write(encode(row) + "\n")
            output.flush()
    finally:
        client.end()


def summarize(replay, directory, bundle_hash):
    settings = read(directory / "run.json")
    require(settings["bundle_sha256"] == bundle_hash, "replay package mismatch")
    report = {}
    for group in GROUPS:
        with (directory / f"{group}.jsonl").open("rb") as stream:
            rows = [json.loads(line) for line in stream]
        predictions = []
        for row, expected in zip(rows, replay.rows, strict=True):
            require(
                row["group"] == group
                and row["index"] == expected["index"]
                and row["sha256"] == expected["sha256"]
                and row["human"] == expected["human"]
                and row["pos"] < settings["watermark"],
                f"mismatched input at {row['index']}",
            )
            predictions.append(parse_action(row["text"], replay.schema))
        stats = score(replay, predictions)
        stats.update(
            valid=len(predictions),
            resets=[row["index"] for row in rows if row["reset"]],
            missing_history=[
                row["index"] for row in rows if row["seq"] > 1 and row["history_rows"] != 48
            ],
            actions_evicted=sum(row["actions_evicted"] for row in rows),
            action_blocks_peak=max(row["action_dead_blocks"] for row in rows),
            vision_evicted=sum(row["evicted"] for row in rows),
            pos_max=max(row["pos"] for row in rows),
            offloaded=sum(row["offloaded"] for row in rows),
            frame_sequence_sha256=sha256(
                b"".join(bytes.fromhex(row["sha256"]) for row in rows)
            ).hexdigest(),
        )
        require(
            stats["resets"]
            and stats["vision_evicted"] > 0
            and (stats["actions_evicted"] > 0)
            == (stats["action_blocks_peak"] > 0)
            == (group == "linked"),
            f"missing or unexpected evictions: {group}",
        )
        for name in ("pp", "dec", "wall", "evict_ms"):
            values = sorted(row[name] for row in rows)
            stats[name] = {
                "p50": statistics.median(values),
                "p95": values[math.ceil(COUNT * 0.95) - 1],
            }
        report[group] = stats
    return {"settings": settings, "groups": report}


def run(args, replay, bundle_hash):
    cards = os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",")
    require(
        len(cards) == len({card.lower() for card in cards}) == 2
        and all(
            re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", card)
            for card in cards
        ),
        "main agent must pre-check two distinct GPUs, then bind main,vision by full UUID",
    )
    require(args.watermark in (56000, CONTEXT), "use native 56000 or explicit 65536 watermark")
    require(args.model.is_file(), "missing model pack")
    cmd = [
        str(args.engine.resolve()),
        "--serve",
        "--model",
        str(args.model),
        "--gpu",
        "0",
        "--vision-gpu",
        "1",
        "--kv",
        "int8",
        "--max-context",
        str(CONTEXT),
        "--vision-resident",
        "1024",
        "--grammar",
        "on",
        "--prompt-cache-root",
        "64",
        "--ple-io",
        "ram",
        "--tail-role-token",
        "8678",
        "--reproducible",
    ]
    settings = {
        "command": cmd,
        "gpu_uuids": cards,
        "bundle_sha256": bundle_hash,
        "engine_sha256": digest(args.engine),
        "watermark": args.watermark,
        "keep": KEEP,
        "action_keep": {"vision": None, "linked": ACTION_KEEP},
        "max_new": MAX_NEW,
        "temperature": 0,
        "hz": HZ,
        "count": COUNT,
        "goals": [clip["goal"] for clip in replay.clips],
        "system_sha256": sha256(replay.system.encode()).hexdigest(),
    }
    args.out.mkdir(parents=True, exist_ok=False)
    with (args.out / "run.json").open("x", encoding="utf-8") as output:
        output.write(encode(settings) + "\n")
    engine = replay.bench.memory.stream.Engine(cmd, args.out / "engine.log", str(args.model))
    try:
        for group in GROUPS:
            with (args.out / f"{group}.jsonl").open("x", encoding="utf-8") as output:
                measure(engine, replay, group, args.watermark, output)
    finally:
        engine.stop()
    report = summarize(replay, args.out, bundle_hash)
    with (args.out / "summary.json").open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, ensure_ascii=False, allow_nan=False)
    print(args.out / "summary.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    if Path(__file__).name != "__main__.py":
        pack = commands.add_parser("prepare")
        pack.add_argument("--data", type=Path, default=Path("E:/Data"))
        pack.add_argument("--benchmarks", type=Path, default=Path("E:/FlowTrainer/benchmarks"))
        pack.add_argument("--out", type=Path, required=True)
        prepare(parser.parse_args())
        return
    for name in ("check", "run", "score"):
        command = commands.add_parser(name)
        command.add_argument("--basalt", type=Path, default=Path.cwd(), help="Basalt source root")
        if name != "check":
            command.add_argument("--out", type=Path, required=True)
        if name == "run":
            command.add_argument("--engine", type=Path, required=True)
            command.add_argument("--model", type=Path, required=True)
            command.add_argument("--watermark", type=int, default=56000)
    args = parser.parse_args()
    sys.path[:0] = [str(args.basalt.resolve() / "tests/program"), str(args.basalt.resolve())]
    import anti_collapse_test as bench

    bundle = Path(sys.argv[0])
    bundle_hash = digest(bundle)
    with ZipFile(bundle) as archive:
        replay = Replay(archive, bench)
        if args.command == "check":
            check(replay)
        elif args.command == "score":
            print(encode(summarize(replay, args.out, bundle_hash)))
        else:
            run(args, replay, bundle_hash)


if __name__ == "__main__":
    main()
