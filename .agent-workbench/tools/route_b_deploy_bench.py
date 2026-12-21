"""Dual-GPU Basalt Route B deployment. Run abba, trace and eval from the Basalt root.

Keep route_a_bench.py and dual_gpu_bench.py alongside this tool. Bind two checked
GPU UUIDs in CUDA_VISIBLE_DEVICES, LLM first. Only trace uses CUPTI injection.
ABBA times adjacent completed decisions, excluding the first warmup decisions of
each fresh engine. Each trial starts at the same 24 Hz source, not the same set
of latched indices. P50/P95 follow route_a_bench. Memory readings are samples
of total device usage, not process peaks. Eval is isolated from speed tests.
Run check and score offline; score uses the local FlowTrainer environment and
its original native_v1 and temporal_v2 group A receipts, not a remeasured A2.
"""

import argparse
import hashlib
import json
import math
import os
import re
import signal
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

MODEL_SHA = "09bc931b1a7b8e2544fcc2b9d8c567f72e778fd4b4cbad0d7c21f7a74e3d07c0"
EVAL_SHA = "5fe23d8cfebe1fdc7944f10efc7f5161d3e7bf41ea124781721cc78d320f824a"
RECEIPTS_SHA = "c92ea5eba67accda80d7af4ade5f8f6d1a10bfe2c605fa331d18d2eaad901b66"
USER = "<|im_start|>user\n"
ASSISTANT = "\n<|im_end|>\n<|im_start|>assistant\n"
ORDER = ("A1", "B1", "B2", "A2")
ROWS = {"A": 224, "B": 160}
PACKET_BYTES = {"A": 224 * 2048 * 4, "B": 160 * 2048 * 2}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_eval(root):
    blob = (root / "eval_manifest.json").read_bytes()
    fingerprint = hashlib.sha256(blob).hexdigest()
    if fingerprint != EVAL_SHA:
        raise ValueError("wrong eval_manifest.json SHA-256")
    manifest = json.loads(blob)
    images = {}
    for frame in manifest["frames"]:
        name = frame["id"]
        pixels = (root / "rgb" / (name + ".rgb")).read_bytes()
        if len(pixels) != 1024 * 576 * 3 or hashlib.sha256(pixels).hexdigest() != frame["rgb_sha256"]:
            raise ValueError(f"wrong RGB24 size or SHA-256: {name}")
        images[name] = pixels
    return fingerprint, manifest, images


def offer(native, session, payload, pts_ms, rgb=False):
    header = f"SESS_FRAME {len(payload)} 42 1024 576 0 pts_ms={pts_ms:.6f}"
    native.send_binary(session, header + (" rgb=1" if rgb else ""), payload)


def latch(native, session, mode, close, exact):
    tail = close.encode("utf-8")
    native.send_binary(session, f"SESS_FRAME 0 {44 if exact else 43} 1 1 {len(tail)}", tail)
    fields = session.step_line()
    if fields[:2] != ["SESS_FRAME_OK", "0"] or len(fields) != (17 if mode == "B" else 13):
        raise RuntimeError(f"expected dual-GPU {mode} latch: {fields}")
    row = {"pos": int(fields[2]), "vt": int(fields[3]), "enc_ms": float(fields[4]), "source_seq": int(fields[5]),
               "total_completed": int(fields[6]), "history_rows": int(fields[7]), "age_ms": float(fields[8]),
               "wait_ms": float(fields[9]), "d2h_ms": float(fields[10]), "xfer_ms": float(fields[11]),
               "transport": fields[12], "packet_bytes": PACKET_BYTES[mode]}
    if mode == "B":
        row.update(compress_ms=float(fields[13]), packet_bytes=int(fields[14]), pts_ms=float(fields[15]),
                   history_frames=int(fields[16]))
        if row["history_rows"] != 16 or not 0 <= row["history_frames"] < min(25, row["total_completed"]):
            raise RuntimeError(f"invalid compressor history: {fields}")
        if row["compress_ms"] <= 0:
            raise RuntimeError(f"missing compressor timing: {fields}")
    if (row["vt"] != ROWS[mode] or row["transport"] not in ("peer", "pinned")
            or row["packet_bytes"] != PACKET_BYTES[mode] or not 1 <= row["total_completed"] <= row["source_seq"]
            or any(not math.isfinite(value) or value < 0 for key, value in row.items() if key.endswith("_ms"))):
        raise RuntimeError(f"unexpected {mode} packet: {fields}")
    return row


def prompt_parts(tokenizer, item):
    start, _, user, _, _ = item["controls"]
    head = "<|im_start|>system\n"
    system = start["system"]
    end = "<|im_end|>\n"
    prompt = head + system + end + USER + end
    start_byte = len(head.encode())
    end_byte = start_byte + len(system.encode())
    spans = [(start_byte, end_byte)]
    cuts = [start_byte, end_byte, end_byte + len(end), end_byte + len(end + USER)]
    assistant = ASSISTANT + ("" if item["task"] == "screenspot" else "<think></think>")

    def literal(text):
        return tokenizer.encode(text, parse_special=True)

    def plain(text):
        return tokenizer.encode(text, plain=[(0, len(text))])

    prefix = literal(head) + plain(system) + literal(end) + literal(USER) + plain(user["text"]) + literal("<|vision_start|>")
    suffix = literal("<|vision_end|>") + literal("\n") + literal(assistant)
    if item["prefix_ids"] != prefix or item["suffix_ids"] != suffix:
        raise ValueError(f"tokenizer or prompt mismatch: {item['key']}")
    return prompt, spans, cuts, assistant, len(prefix) + ROWS["B"] + len(suffix)


def predict(native, session, tokenizer, item, images):
    start, _, user, _, step = item["controls"]
    prompt, spans, cuts, assistant, expected_tokens = prompt_parts(tokenizer, item)
    began = perf_counter()
    root = session.start(prompt, start["grammar"], max_new=1, spans=spans, cuts=cuts)
    if root <= 0 or session.compact(USER, plain=False)[0] != root:
        raise RuntimeError("no independent system root")
    user_pos = session.user(user["text"])
    waits = []
    for index, (name, pts) in enumerate(zip(item["ids"], item["pts_ms"], strict=True), 1):
        offer(native, session, images[name], pts, rgb=True)
        session._send("SESS_FLOW WAIT")
        fields = session.step_line()
        if fields != ["SESS_FLOW_OK", "0", str(index), str(index)]:
            raise RuntimeError(f"missing or stale visual completion: {fields}")
        waits.append(fields)
    frame = latch(native, session, "B", "\n", True)
    if (frame["source_seq"], frame["total_completed"], frame["history_frames"],
            frame["pts_ms"], frame["pos"] - user_pos) != (2, 2, 1, 200, ROWS["B"] + 3):
        raise RuntimeError(f"wrong frozen pair: {frame}")
    position = session.user(assistant, plain=False, keep_stop=True)
    if position != expected_tokens:
        raise RuntimeError(f"{item['key']}: prompt length {position} != {expected_tokens}")
    ids, metrics = session.step(step["max_new"], temperature=step["temperature"])
    session.end()
    finish = metrics["finish"]
    if (finish not in ("stop", "length") or metrics["prompt"] != position
            or metrics["gen"] != len(ids) or len(ids) > step["max_new"]):
        raise RuntimeError(f"invalid STEP receipt: {metrics}")
    stops = {tokenizer.ids.get(mark) for mark in ("<|im_end|>", "<|endoftext|>")}
    raw = tokenizer.decode(ids[:-1] if ids and ids[-1] in stops else ids)
    return {"key": item["key"], "raw": raw, "finish": finish, "metrics": metrics, "token_ids": ids, "frame": frame,
                "user_pos": user_pos, "waits": waits, "root": root, "wall_ms": (perf_counter() - began) * 1000}


def score(root, answers):
    from flowtrainer import eval_pilot, evaluation_v2

    if (answers["status"] != "ok" or answers["mode"] != "eval" or answers["model_sha256"] != MODEL_SHA
            or answers["eval_sha256"] != EVAL_SHA or len(answers["predictions"]) != 480):
        raise ValueError("expected a completed 480-request deployment")
    scored = eval_pilot.score(root, answers)
    folder = eval_pilot.SUITE.parent
    receipts = folder / "eval_suite_v2_receipts.jsonl"
    if digest(receipts) != RECEIPTS_SHA:
        raise ValueError("native temporal_v2 receipts changed")
    original = json.loads((folder / "baseline_eval.json").read_bytes())["predictions"]
    manifest = json.loads((folder / "eval_suite_v2.json").read_bytes())
    journal = evaluation_v2.journal(receipts, manifest)
    baseline = [("v1:" + row["id"], row) for row in original]
    baseline.extend(("v2:" + case["key"], journal["A:" + case["key"]]) for case in manifest["cases"])
    predictions = [{"key": key, "raw": row["raw"], "finish": row["metrics"]["finish"]} for key, row in baseline]
    native = eval_pilot.score(root, {"eval_sha256": answers["eval_sha256"], "predictions": predictions})
    scored["minus_native"] = eval_pilot.compare(native, scored)["best_minus_step0"]
    scored["native_672x352"] = {"v1": native["v1"], "v2": native["v2"], "baseline_eval_sha256": eval_pilot.BASELINE_SHA,
                                    "v2_receipts_sha256": RECEIPTS_SHA, "group": "A", "remeasured": False}
    for result in (scored, scored["native_672x352"]):
        calls = [task["calls"] for task in result["v2"].values()]
        correct = sum(entry["count"] for entry in calls)
        total = sum(entry["total"] for entry in calls)
        result["v2_overall"] = {"correct": correct, "total": total, "micro_accuracy": correct / total,
                                "macro_accuracy": sum(entry["rate"] for entry in calls) / len(calls)}
    return scored


def speed_summary(native, rows):
    result = native.summarize(rows)
    for field in ("xfer_ms", "compress_ms", "history_frames", "packet_bytes"):
        if field in rows[0]:
            result[field] = native.percentiles(row[field] for row in rows)
    result["transports"] = dict(Counter(row["transport"] for row in rows))
    result["skipped_total"] = sum(row["skipped"] for row in rows)
    return result


def measure(native, session, frames, grammar, args, run):
    class Source(native.Producer):
        def send(self, index):
            frame = self.frames[index % len(self.frames)]
            stamp = perf_counter()
            pts = index * 1000 / native.FPS
            item = {"index": index, "file": frame["file"], "at_ms": (stamp - self.origin) * 1000, "pts_ms": pts}
            self.offers.append(item)
            offer(native, self.sess, frame["full"], pts)
            item["write_ms"] = (perf_counter() - stamp) * 1000
            return stamp

    mode = run["arm"]
    run["root"] = native.start(session, native.TASK, grammar)
    rows = run["rows"] = []
    previous_seq = previous_count = 0
    origin = previous_done = previous_ack = perf_counter()
    source = Source(session, frames, origin, 0)
    offers = run["offers"] = source.offers

    def receive(exact):
        packet = latch(native, session, mode, native.CLOSE, exact)
        seq, count = packet["source_seq"], packet["total_completed"]
        if not (previous_seq < seq <= len(offers) and 0 < count - previous_count <= seq - previous_seq):
            raise RuntimeError(f"nonmonotonic or unknown completion: {packet}")
        if mode == "B" and abs(packet["pts_ms"] - offers[seq - 1]["pts_ms"]) > .01:
            raise RuntimeError(f"wrong latched PTS: {packet}")
        return packet

    with source:
        for index in range(args.count):
            signal.alarm(120)
            source.wait_after(previous_seq)
            if index:
                session.user(native.OPEN, plain=False)
            row = receive(False)
            ack = perf_counter()
            seq, count = row["source_seq"], row["total_completed"]
            done, result = native.step(session)
            row.update(result)
            row.update(index=index + 1, source=offers[seq - 1]["file"], skipped=seq - previous_seq - 1,
                       completed_delta=count - previous_count, ack_interval_ms=(ack - previous_ack) * 1000,
                       wall_ms=(done - previous_done) * 1000, gap_ms=(ack - previous_done) * 1000,
                       source_to_done_ms=(done - origin) * 1000 - offers[seq - 1]["at_ms"])
            rows.append(row)
            if row["offloaded"] or row["prompt"] != row["pos"]:
                raise RuntimeError(f"expert spill or incorrect prompt: {row}")
            previous_seq, previous_count, previous_ack, previous_done = seq, count, ack, done
    if len(offers) > previous_seq:
        session.user(native.OPEN, plain=False)
        run["drain"] = receive(True)
        if run["drain"]["source_seq"] != len(offers):
            raise RuntimeError("final barrier missed an offer")
        previous_count = run["drain"]["total_completed"]
    run.update(submitted=len(offers), completed=previous_count, unencoded=len(offers) - previous_count,
               unused_completed=previous_count - len(rows),
               submit_hz=native.rate(len(offers) - 1, offers[-1]["at_ms"] - offers[0]["at_ms"]))
    run["summary"] = speed_summary(native, rows[args.warmup:])


def abba_summary(native, runs, warmup):
    if tuple(run["name"] for run in runs) != ORDER:
        raise ValueError("expected complete A1 B1 B2 A2 order")
    summaries = {}
    for arm in ("A", "B"):
        trials = [run for run in runs if run["arm"] == arm]
        rows = [row for run in trials for row in run["rows"][warmup:]]
        summary = speed_summary(native, rows)
        summary["trial_hz"] = [run["summary"]["hz"] for run in trials]
        summary["max_sampled_active_mib"] = {
            card: max(run["mem_active_mib"][card] for run in trials) for card in trials[0]["mem_active_mib"]
        }
        for key in ("submitted", "completed", "unencoded", "unused_completed"):
            summary["all_" + key] = sum(run[key] for run in trials)
        summaries[arm] = summary
    baseline, candidate = summaries["A"], summaries["B"]
    changes = {field: [round(new - old, 3) for old, new in zip(baseline[field], candidate[field], strict=True)]
               for field in ("wall_ms", "source_to_done_ms", "pp_ms", "dec_ms", "enc_ms", "xfer_ms",
                             "wait_ms", "packet_bytes")}
    changes["hz"] = round(candidate["hz"] - baseline["hz"], 3)
    changes["hz_ratio"] = candidate["hz"] / baseline["hz"]
    return dict(**summaries, B_minus_A=changes)


def intervals(spans, begin, end):
    merged = []
    for start, stop in sorted(spans):
        start, stop = max(start, begin), min(stop, end)
        if stop <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    return merged


def trace_summary(path, completed):
    """Inspect tests/program/vision_trace.cpp records, excluding the ViT warmup from overlap."""
    with path.open(encoding="utf-8") as records:
        summary = trace_activity(records, completed)
    return {"trace_sha256": digest(path), **summary}


def trace_activity(records, completed):
    activity = [[], []]
    names = {"vision": Counter(), "compressor": Counter()}
    tails = []
    fusions = 0
    for line in records:
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            raise ValueError(f"incomplete or dropped CUPTI records: {line.strip()}")
        start, end, device, context, stream = map(int, fields[:5])
        if device not in (0, 1) or not 0 < start < end:
            raise ValueError(f"bad CUPTI interval: {line.strip()}")
        activity[device].append((start, end))
        kernel = fields[5]
        category = None
        if "compressor_" in kernel:
            category = "compressor"
            fusions += int("compressor_fuse" in kernel)
        elif "6basalt6vision" in kernel or "basalt::vision::" in kernel:
            category = "vision"
            if "bias_copy_k" in kernel:
                tails.append(end)
        if category:
            names[category][f"{device}:{context}:{stream}"] += 1
            if device != 1:
                raise ValueError(f"{category} kernel on LLM GPU: {line.strip()}")
    if (not all(activity) or len(tails) != completed + 1 or fusions != completed
            or set(names["vision"]) != set(names["compressor"])):
        raise ValueError(f"incomplete trace: {len(tails)} projection tails, {fusions=}, {completed=}, {names}")
    begin, end = min(tails), max(stop for _, stop in activity[1])
    main, visual = [intervals(spans, begin, end) for spans in activity]
    if not main or not visual:
        raise ValueError("no post-warmup kernel activity on both GPUs")
    busy = sum(stop - start for start, stop in visual)
    overlap = 0
    cursor = 0
    for start, stop in main:
        while cursor < len(visual) and visual[cursor][1] <= start:
            cursor += 1
        other = cursor
        while other < len(visual) and visual[other][0] < stop:
            overlap += min(stop, visual[other][1]) - max(start, visual[other][0])
            other += 1
    return {"compressor_fusions": fusions, "kernels_per_device": list(map(len, activity)), "dropped": 0,
                "named_by_device_context_stream": names, "named_vision_or_compressor_on_gpu0": 0,
                "projection_tails": len(tails), "vision_device_busy_ms": busy / 1e6, "overlap_ms": overlap / 1e6,
                "overlap_fraction": overlap / busy,
                "scope": "Named kernels only; not proof of zero host, PCIe, memory or library contention."}


def cards_from_env():
    cards = os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",")
    uuid = r"GPU-[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}"
    if len({card.lower() for card in cards}) != 2 or len(cards) != 2 or not all(
            re.fullmatch(uuid, card) for card in cards):
        raise ValueError("bind two distinct, pre-checked GPU UUIDs (LLM,vision)")
    if any(os.environ.get(key) for key in ("CUDA_INJECTION64_PATH", "BASALT_VISION_TRACE")):
        raise ValueError("unset inherited profiling variables; only trace --cupti may enable injection")
    return cards


def command(args, arm):
    cmd = [str(args.engine.resolve()), "--serve", "--model", str(args.model), "--gpu", "0", "--kv", "int8",
           "--max-context", "32768", "--vision-resident", "1024", "--grammar", "on",
           "--prompt-cache-root", "1" if args.mode == "eval" else "64", "--ple-io", "ram",
           "--tail-role-token", "8678", "--reproducible", "--vision-gpu", "1"]
    if arm == "B":
        cmd.extend(["--vision-compressor", str(args.vision_compressor)])
    return cmd


def evaluate(native, session, tokenizer, manifest, images, result, save):
    predictions = result["predictions"] = []
    for item in manifest["items"]:
        signal.alarm(120)
        predictions.append(predict(native, session, tokenizer, item, images))
        if len(predictions) % 40 == 0:
            print(f"eval {len(predictions)}/480", flush=True)
            save()
    result["finishes"] = dict(Counter(row["finish"] for row in predictions))
    result["timing"] = {
        field: native.percentiles(row["frame"][field] for row in predictions)
        for field in ("compress_ms", "xfer_ms", "enc_ms", "age_ms")
    }


def deploy(args, result, save):
    cards = cards_from_env()
    sys.path.insert(0, str(Path.cwd()))
    import dual_gpu_bench as dual
    import route_a_bench as native

    order = ORDER if args.mode == "abba" else ("B",)
    logs = {name: args.out.with_suffix(f".{name}.log") for name in order}
    trace_path = args.out.with_suffix(".kernels.txt")
    for path in [*logs.values(), *([trace_path] if args.mode == "trace" else [])]:
        if path.exists():
            raise FileExistsError(path)
    result.update(cards=cards, engine_sha256=digest(args.engine), compressor_sha256=digest(args.vision_compressor),
                  scripts={path.name: digest(path) for path in (Path(__file__), Path(native.__file__), Path(dual.__file__))},
                  model_sha256=digest(args.model), runs=[])
    if result["model_sha256"] != MODEL_SHA:
        raise ValueError("expected the frozen NVFP4 pack used for feature extraction")
    if args.mode == "eval":
        from serve.engine.modelfile import ModelFile, tokenizer_files
        from serve.server import tokenizer_of

        fingerprint, manifest, images = load_eval(args.eval_root)
        tokenizer = tokenizer_of(tokenizer_files(ModelFile(str(args.model))))
        if tokenizer.ids["<|image_pad|>"] != manifest["image_pad_id"]:
            raise ValueError("wrong image pad")
        result.update(eval_sha256=fingerprint, transport="1024x576 RGB24; WAIT each; exact latch once")
    else:
        grammar = json.loads(args.schema.read_bytes())
        paths = sorted(args.input.glob("*.jpg"),
                       key=lambda path: re.sub(r"\d+", lambda match: match.group().zfill(16), path.name))
        frames = [native.prepare(path, []) for path in paths[:args.count * 5]]
        if not frames:
            raise ValueError("expected 1024x576 RGB JPEG frames")
        result.update(count=args.count, warmup=args.warmup, fps=native.FPS, grammar=grammar, task=native.TASK,
                      sources={frame["file"]: frame["digest"] for frame in frames})
    if args.mode == "trace":
        result.update(cupti_sha256=digest(args.cupti), trace_path=str(trace_path))
        os.environ.update(CUDA_INJECTION64_PATH=str(args.cupti.resolve()), BASALT_VISION_TRACE=str(trace_path.resolve()))
    signal.signal(signal.SIGTERM, native.abort)
    signal.signal(signal.SIGALRM, native.abort)
    for name in order:
        arm = name[0]
        cmd = command(args, arm)
        run = {"name": name, "arm": arm, "cmd": cmd, "log": str(logs[name]), "mem_before_mib": dual.memory(cards)}
        result["runs"].append(run)
        save()
        with native.engine(cmd, ",".join(cards), logs[name], run) as session:
            if args.mode == "eval":
                evaluate(native, session, tokenizer, manifest, images, result, save)
            else:
                measure(native, session, frames, grammar, args, run)
            run["mem_active_mib"] = dual.memory(cards)
            if args.mode != "eval":
                session.end()
        run["mem_after_mib"] = dual.memory(cards)
        print(name, run.get("summary", result.get("finishes")), run["mem_active_mib"], flush=True)
        save()
    if args.mode == "abba":
        result["summary"] = abba_summary(native, result["runs"], args.warmup)
    elif args.mode == "trace":
        result["trace"] = trace_summary(trace_path, run["completed"])


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("abba", "trace", "eval", "check", "score"):
        sub = commands.add_parser(mode)
        if mode != "check":
            sub.add_argument("--out", type=Path, required=True, help="new JSON evidence file")
        if mode in ("abba", "trace", "eval"):
            sub.add_argument("--engine", type=Path, default=Path("bin/basalt"))
            sub.add_argument("--model", type=Path, required=True)
            sub.add_argument("--vision-compressor", type=Path, required=True, help="exported Route B weights")
        if mode in ("abba", "trace"):
            sub.add_argument("--input", type=Path, required=True, help="1024x576 JPEG sequence directory")
            sub.add_argument("--schema", type=Path, default=Path("../schema.json"))
            sub.add_argument("--count", type=int, default=48 if mode == "abba" else 14)
            sub.add_argument("--warmup", type=int, default=3)
        if mode == "trace":
            sub.add_argument("--cupti", type=Path, required=True, help="compiled tests/program/vision_trace.cpp .so")
        if mode in ("eval", "check", "score"):
            sub.add_argument("--eval-root", type=Path, required=True, help="shared eval_pilot directory")
        if mode == "score":
            sub.add_argument("--answers", type=Path, required=True)
    args = parser.parse_args()
    if args.mode in ("abba", "trace") and not 0 <= args.warmup < args.count <= 100:
        parser.error("require 0 <= warmup < count <= 100")
    if args.mode != "check" and args.out.suffix != ".json":
        parser.error("--out must be a new .json file")
    return args


def main():
    args = arguments()
    if args.mode == "check":
        fingerprint, manifest, images = load_eval(args.eval_root)
        print(json.dumps({"eval_sha256": fingerprint, "frames": len(images), "requests": len(manifest["items"])}))
        return
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.exists():
        raise FileExistsError(args.out)
    if args.mode == "score":
        result = score(args.eval_root, json.loads(args.answers.read_bytes()))
        with args.out.open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False, allow_nan=False, indent=2)
        print(json.dumps(result["minus_native"]))
        return
    result = {"mode": args.mode, "status": "running", "argv": sys.argv, "started_utc": datetime.now(UTC).isoformat()}

    def save():
        temp = args.out.with_suffix(".json.partial")
        with temp.open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False, allow_nan=False, indent=2)
        temp.replace(args.out)

    with args.out.open("x", encoding="utf-8") as output:
        json.dump(result, output)
    try:
        deploy(args, result, save)
        result["status"] = "ok"
    except BaseException as error:
        result.update(status="failed", error=repr(error))
        raise
    finally:
        save()


if __name__ == "__main__":
    main()
