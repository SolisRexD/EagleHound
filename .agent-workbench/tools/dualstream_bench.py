"""Compare Basalt binaries on the same JPEG sequences. Run from the Basalt checkout."""

import argparse
import hashlib
import io
import json
import statistics
import subprocess
import sys
import threading
from pathlib import Path
from time import perf_counter, sleep

from PIL import Image, ImageDraw

root = Path.cwd()
sys.path[:0] = [str(root), str(root / "tests/program")]

import sess_stream_test as stream
import split_vision_test as vision
from serve.engine.process_sess import SessClient


def prepare(folder, count):
    images = []
    paths = sorted(folder.glob("frame_*.png"))
    if not paths:
        raise ValueError(f"No captured frames in {folder}")
    for index in range(count + 1):
        with Image.open(paths[index % len(paths)]) as image:
            rgb = image.convert("RGB")
        if count > len(paths):
            draw = ImageDraw.Draw(rgb)
            left = 8 + (index * 7) % (rgb.width - 64)
            top = 8 + (index * 5) % (rgb.height - 36)
            draw.rectangle((left, top, left + 48, top + 20), fill="black")
            draw.text((left + 4, top + 3), str(index), fill="white")
        encoded = io.BytesIO()
        rgb.save(encoded, format="JPEG", quality=85)
        images.append(encoded.getvalue())
    return rgb.size, images


def stream_run(client, size, images, grammar, system, args):
    width, height = size
    count = len(images) - 1
    assert client.start(system, grammar, max_new=1) > 0
    rows = []
    vrams = []

    def send(index):
        prefix = "\n<|im_start|>user\n" if index % 80 else ""
        client.frame_pair_send(
            images[index], images[index + 1], width, height, stream.FRAME_CLOSE,
            pre_text=prefix + f"<{index / 10:.1f} seconds>", fmt=1
        )

    last = perf_counter()
    for index in range(count):
        if index and index % 80 == 0:
            before, after = client.compact("<|im_start|>user\n", plain=False)
            assert 0 < before <= after < 2048
            client.user("Continue the visual task.\n")
        if args.serial or index % 80 == 0:
            send(index)
        pos, tokens, enc = client.frame_pair_recv()
        ack = perf_counter()
        client.step_send(64, temperature=0)
        prefetch = not args.serial and index + 1 < count and (index + 1) % 80 != 0
        early = prefetch and args.mid_prefill and index % 80 != 0
        if early:
            sleep(min(rows[-1]["pp_ms"] / 2, 40) / 1000)
            send(index + 1)
        ids = []
        while True:
            fields = client.step_line()
            if fields[0] == "SESS_DONE":
                break
            assert fields[0] == "T", fields
            ids.append(int(fields[1]))
            if len(ids) == 1 and prefetch and not early:
                send(index + 1)
        now = perf_counter()
        assert ids and fields[6] == "stop", fields
        rows.append({
            "index": index + 1, "pos": pos, "vt": tokens, "enc_ms": enc,
            "gap_ms": round((ack - last) * 1000, 3), "wall_ms": round((now - last) * 1000, 3),
            "pp_ms": float(fields[4]), "dec_ms": float(fields[5]), "gen": len(ids),
            "hits": int(fields[10]), "lookups": int(fields[11]), "offloaded": int(fields[16]),
            "greedy": hashlib.sha256(json.dumps(ids).encode()).hexdigest(),
        })
        last = now
        if count >= 500 and (index + 1) % 50 == 0:
            vrams.append(int(subprocess.check_output([
                "nvidia-smi", "-i", args.gpu_uuid, "--query-gpu=memory.used", "--format=csv,noheader,nounits"
            ])))
            print("soak", index + 1, "VRAM MiB", vrams[-1], flush=True)
            last = perf_counter()
    client.end()
    data = rows[3:]
    summary = {}
    for key in ("wall_ms", "gap_ms", "pp_ms", "dec_ms", "enc_ms"):
        values = sorted(row[key] for row in data)
        summary[key] = [round(statistics.median(values), 2), values[round(.95 * (len(values) - 1))]]
    summary["tok_s"] = round(1000 * sum(row["gen"] for row in data) / sum(row["dec_ms"] for row in data))
    summary["hz"] = round(1000 * len(data) / sum(row["wall_ms"] for row in data), 2)
    print(size, count, summary, flush=True)
    return {"summary": summary, "rows": rows, "vram_mib": vrams}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine")
    parser.add_argument("model")
    parser.add_argument("frames", type=Path)
    parser.add_argument("latch_schema", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--gpu-uuid", required=True)
    parser.add_argument("--soak", action="store_true")
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--serial", action="store_true")
    timing.add_argument("--mid-prefill", action="store_true")
    parser.add_argument("--count", type=int, default=48)
    args = parser.parse_args()
    cmd = [args.engine, "--serve", "--model", args.model, "--gpu", "0", "--kv", "int8",
           "--max-context", "32768", "--vision-resident", "1024", "--grammar", "on",
           "--prompt-cache-root", "64", "--ple-io", "ram", "--tail-role-token", "8678",
           "--reproducible"]
    result = {"cmd": cmd, "serial": args.serial, "mid_prefill": args.mid_prefill,
              "gpu": args.gpu_uuid, "runs": {}}
    latch = json.loads(args.latch_schema.read_text(encoding="utf8"))
    system = ("<|im_start|>system\nUse the most recent pair of frames to choose one short game "
              "action as JSON. m is move (L, R, U, DN, S), j is jump (0 or 1), a is special action "
              "(N for none). Stay still if the view is unclear. " + "Answer in JSON only. " * 6
              + "<|im_end|>\n<|im_start|>user\n")
    engine = stream.Engine(cmd, args.out.with_suffix(".log"), args.model)
    try:
        client = SessClient(engine.p.stdin, threading.Lock(), engine.p.stdout.readline)
        cases = [(128, "latch"), (256, "latch"), (128, "summary")]
        if args.soak:
            cases.append((128, "soak"))
        for tier, name in cases:
            size, images = prepare(args.frames / f"tier_{tier}", 500 if name == "soak" else args.count)
            key = f"{tier}_{name}"
            result["runs"][key] = stream_run(
                client, size, images, json.loads(stream.SCHEMA) if name == "summary" else latch,
                stream.SYSTEM if name == "summary" else system, args,
            )
            args.out.write_text(json.dumps(result, indent=2))
        if args.soak:
            image = (args.frames / "tier_128/frame_001.png").resolve()
            embedding = args.out.with_suffix(".sve").resolve()
            count, nx, ny = vision.Engine.enc(engine, image, embedding)
            assert count == nx * ny > 0
            pads = vision.IMAGE_PAD * count
            assert vision.Engine.geni(engine, f"{vision.VISION_START}{pads}{vision.VISION_END}\nDescribe.", embedding)
            embedding.unlink()
            engine.send("GEN 8 temperature=0 42,43,44")
            ids = []
            while True:
                fields = engine.read().split()
                if fields[0] == "DONE":
                    break
                if fields[0] == "T":
                    ids.append(int(fields[1]))
            assert ids
            print("ENC, GENI, GEN OK", flush=True)
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
