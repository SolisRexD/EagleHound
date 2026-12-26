"""Route 34 engineering benchmark. Run under Linux from the selected Basalt build root."""

import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import route_b_deploy_bench as bench

ORDER = ("S1", "A1", "B1", "B2", "A2", "S2")
bench.ROWS["B"] = 236
bench.PACKET_BYTES["B"] = 236 * 2048 * 2


def idle(cards):
    for attempt in range(6):
        dashboard = json.loads(subprocess.check_output(
            ["curl", "-fsS", "--max-time", "10", "https://lab.2ndelement.tech/api/gpus"]))
        owners = {item["idx"]: item for item in dashboard}
        readings = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=index,uuid,pci.bus_id,memory.used,utilization.gpu,power.limit",
             "--format=csv,noheader,nounits"], text=True).splitlines()
        processes = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"], text=True)
        evidence = {}
        for line in readings:
            index, uuid, pci, used, util, watts = map(str.strip, line.split(","))
            if uuid not in cards:
                continue
            row = owners[index]
            if index in ("2", "5") or "5090" not in row["name"]:
                raise RuntimeError("wrong GPU")
            evidence[uuid] = dict(index=index, pci=pci, memory=int(used), util=int(util), limit=watts,
                                  workbench_memory=row["mem_used"], workbench_util=row["util"],
                                  processes=len(row["processes"]), container_count=len(row["container_usage"]),
                                  smi_processes=processes.count(uuid))
        if set(evidence) != set(cards):
            raise RuntimeError("GPU identity changed")
        if all(max(entry["memory"], entry["workbench_memory"]) <= 550 and not any(
                entry[key] for key in ("util", "workbench_util", "processes", "container_count", "smi_processes"))
                for entry in evidence.values()):
            return dict(utc=datetime.now(UTC).isoformat(), cards=evidence)
        if attempt < 5:
            time.sleep(2)
    raise RuntimeError(f"GPU conflict or stale readings: {evidence}")


def check_weights(path):
    with path.open("rb") as stream:
        if stream.read(16) != struct.pack("<8sII", b"FLOWB002", 48_951_297, 500):
            raise ValueError("expected FLOWB002 DirectionPerceiver")
    if path.stat().st_size != 16 + 2 * 48_951_297:
        raise ValueError("wrong BF16 parameter payload length")
    return bench.digest(path)


def check_packet(frame):
    if (frame["vt"] != 236 or frame["history_rows"] != 16
            or frame["packet_bytes"] != 966656 or frame["transport"] != "pinned"
            or frame["history_frames"] not in (0, 1)):
        raise ValueError(f"invalid 236-row transport: {frame}")


def trace(path, completed):
    kernels = [[], []]
    named = {"vision": Counter(), "compressor": Counter()}
    tails, fusions = [], []
    with path.open(encoding="utf-8") as source:
        for line in source:
            parts = line.split(maxsplit=5)
            if len(parts) != 6:
                raise ValueError(f"incomplete CUPTI trace: {line}")
            start, stop, device, context, stream = map(int, parts[:5])
            if device not in (0, 1) or not 0 < start < stop:
                raise ValueError(f"invalid kernel interval: {line}")
            kernels[device].append((start, stop))
            name = parts[5]
            if "compressor_" in name:
                category = "compressor"
                if "compressor_fuse_direction" in name:
                    fusions.append(stop)
            elif "6basalt6vision" in name or "basalt::vision::" in name:
                category = "vision"
                if "bias_copy_k" in name:
                    tails.append(stop)
            else:
                continue
            named[category][f"{device}:{context}:{stream}"] += 1
            if device != 1:
                raise ValueError(f"visual work on main device: {line}")
    if len(fusions) != completed or completed < 1 or len(tails) - 2 * completed not in (1, 2):
        raise ValueError(f"projection tails={len(tails)}, fusions={len(fusions)}, completed={completed}")
    warmup = len(tails) - 2 * completed
    begin = sorted(tails)[warmup - 1]
    end = max(stop for _, stop in kernels[1])
    main, vision = (bench.intervals(spans, begin, end) for spans in kernels)
    if not main or not vision:
        raise ValueError("missing post-warmup activity")
    busy = sum(stop - start for start, stop in vision)
    main_busy = sum(stop - start for start, stop in main)
    total = sum(stop - start for start, stop in bench.intervals(main + vision, begin, end))
    return dict(sha256=bench.digest(path), dropped=0, named=named, kernels=list(map(len, kernels)),
                projection_tails=len(tails), warmup_tails=warmup, fusions=len(fusions),
                vision_ms=busy / 1e6, overlap_ms=(busy + main_busy - total) / 1e6)


def summary(native, runs, warmup):
    if tuple(run["name"] for run in runs) != ORDER:
        raise ValueError("missing trial")
    result = {}
    for arm in "SAB":
        trials = [run for run in runs if run["arm"] == arm]
        rows = [row for run in trials for row in run["rows"][warmup:]]
        stats = native.summarize(rows) if arm == "S" else bench.speed_summary(native, rows)
        stats["memory_mib"] = {card: max(run["mem_active_mib"][card] for run in trials)
                               for card in trials[0]["mem_active_mib"]}
        stats["trial_hz"] = [run["summary"]["hz"] for run in trials]
        stats["submitted"] = sum(run["submitted"] for run in trials)
        stats["encoded"] = sum(run["completed"] for run in trials)
        stats["unique_outputs"] = len({tuple(row["ids"]) for row in rows})
        result[arm] = stats
    return result


def measure(args, result, save):
    sys.path.insert(0, str(Path.cwd()))
    import dual_gpu_bench as dual
    import route_a_bench as native

    cards = bench.cards_from_env()
    order = ORDER if args.mode == "abba" else ("B",)
    tools = (Path(__file__), Path(bench.__file__), Path(native.__file__), Path(dual.__file__))
    result.update(cards=cards, runs=[], scripts={path.name: bench.digest(path) for path in tools},
                  engine_sha256=bench.digest(args.engine), compressor_sha256=check_weights(args.vision_compressor),
                  model_sha256=bench.digest(args.model))
    manifest_path = args.vision_compressor.with_suffix(".json")
    weights = json.loads(manifest_path.read_bytes())
    if weights["sha256"] != result["compressor_sha256"] or weights["format"] != "FLOWB002":
        raise ValueError("compressor manifest mismatch")
    result.update(checkpoint=weights["checkpoint"], layout_sha256=bench.digest(manifest_path))
    if result["model_sha256"] != bench.MODEL_SHA:
        raise ValueError("wrong NVFP4 model")
    if args.mode == "eval":
        from serve.engine.modelfile import ModelFile, tokenizer_files
        from serve.server import tokenizer_of

        fingerprint, manifest, images = bench.load_eval(args.eval_root)
        tokenizer = tokenizer_of(tokenizer_files(ModelFile(str(args.model))))
        if tokenizer.ids["<|image_pad|>"] != manifest["image_pad_id"] or len(manifest["items"]) != 480:
            raise ValueError("wrong tokenizer or eval manifest")
        result.update(eval_sha256=fingerprint, transport="1024x576 RGB24, WAIT each, exact latch once")
    else:
        grammar = json.loads(args.schema.read_bytes())
        paths = sorted(args.input.glob("*.jpg"),
                       key=lambda path: re.sub(r"\d+", lambda match: match.group().zfill(16), path.name))
        frames = [native.prepare(path, ["base"]) for path in paths[:args.count * 5]]
        if len(frames) < args.count + 1:
            raise ValueError("too few source frames")
        result.update(count=args.count, warmup=args.warmup, fps=native.FPS, grammar=grammar, task=native.TASK,
                      sources={frame["file"]: frame["digest"] for frame in frames})
    if args.mode == "trace":
        trace_path = args.out.with_suffix(".kernels.txt")
        if trace_path.exists():
            raise FileExistsError(trace_path)
        result.update(cupti_sha256=bench.digest(args.cupti), trace_path=str(trace_path))
        os.environ.update(CUDA_INJECTION64_PATH=str(args.cupti.resolve()), BASALT_VISION_TRACE=str(trace_path.resolve()))
    signal.signal(signal.SIGTERM, native.abort)
    signal.signal(signal.SIGALRM, native.abort)
    for name in order:
        arm = name[0]
        active = cards[:1] if arm == "S" else cards
        cmd = bench.command(args, arm)
        if arm == "S":
            cmd = cmd[:cmd.index("--vision-gpu")]
        log = args.out.with_suffix(f".{name}.log")
        if log.exists():
            raise FileExistsError(log)
        run = dict(name=name, arm=arm, cmd=cmd, log=str(log), preflight=idle(active),
                   mem_before_mib=dual.memory(active))
        result["runs"].append(run)
        save()
        with native.engine(cmd, ",".join(active), log, run) as session:
            if args.mode == "eval":
                bench.evaluate(native, session, tokenizer, manifest, images, result, save)
                for prediction in result["predictions"]:
                    check_packet(prediction["frame"])
            elif arm == "S":
                args.gpu_uuid = active[0]
                run.update(rows=[], blocks=[])
                native.run_speed(session, "base", frames, grammar, args, run)
                run.update(run["all_turns"])
            else:
                bench.measure(native, session, frames, grammar, args, run)
                if arm == "B":
                    for row in run["rows"]:
                        check_packet(row)
            run["capabilities"] = session.capabilities
            actual = set(session.capabilities) & {"vision_b160", "vision_b236"}
            if actual != ({"vision_b236"} if arm == "B" else set()):
                raise ValueError(f"engine advertised unexpected vision capabilities: {actual}")
            run["mem_active_mib"] = dual.memory(active)
            if arm != "S" and args.mode != "eval":
                session.end()
        run["mem_after_mib"] = dual.memory(active)
        if any(row["offloaded"] for row in run.get("rows", ())):
            raise ValueError("expert spill")
        print(name, run.get("summary", result.get("finishes")), run["mem_active_mib"], flush=True)
        save()
    if args.mode == "abba":
        result["summary"] = summary(native, result["runs"], args.warmup)
    elif args.mode == "trace":
        result["trace"] = trace(trace_path, run["completed"])


def main():
    args = bench.arguments()
    if args.mode == "check":
        fingerprint, manifest, images = bench.load_eval(args.eval_root)
        print(fingerprint, len(manifest["items"]), len(images))
        return
    if args.mode == "score":
        answers = json.loads(args.answers.read_bytes())
        for prediction in answers["predictions"]:
            check_packet(prediction["frame"])
        scored = bench.score(args.eval_root, answers)
        from scripts.sign_score import scores

        scored["scores"] = scores(scored)
        with args.out.open("x", encoding="utf-8") as output:
            json.dump(scored, output, ensure_ascii=False, allow_nan=False, indent=2)
        print(json.dumps(scored["scores"]))
        return
    result = dict(mode=args.mode, status="running", argv=sys.argv, started_utc=datetime.now(UTC).isoformat())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(result, output)

    def save():
        temp = args.out.with_suffix(".json.partial")
        temp.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
        temp.replace(args.out)

    try:
        measure(args, result, save)
        result["status"] = "ok"
    except BaseException as error:
        result.update(status="failed", error=repr(error))
        raise
    finally:
        result.update(ended_utc=datetime.now(UTC).isoformat())
        save()


if __name__ == "__main__":
    main()
