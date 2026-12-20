"""Run from Basalt with route_a_bench.py alongside this script. One process per measured configuration."""

import argparse
import hashlib
import io
import json
import os
import signal
import subprocess
from pathlib import Path
from time import perf_counter, sleep

from PIL import Image

import route_a_bench as native


def memory(cards):
    return {card: int(subprocess.check_output(
        ["/usr/bin/nvidia-smi", "-i", card, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
        text=True, timeout=10)) for card in cards}


class Source(native.Producer):
    def send(self, index):
        frame = self.frames[index % len(self.frames)]
        begin = perf_counter()
        self.offers.append({"index": index, "file": frame["file"], "at_ms": (begin - self.origin) * 1000})
        payload = frame["full"]
        native.send_binary(self.sess, f"SESS_FRAME {len(payload)} 42 {frame['size']} 0", payload)
        self.offers[-1]["write_ms"] = (perf_counter() - begin) * 1000
        return begin


def latch(session, exact):
    post = native.CLOSE.encode()
    native.send_binary(session, f"SESS_FRAME 0 {44 if exact else 43} 1 1 {len(post)}", post)
    fields = session._read()
    if fields[:2] != ["SESS_FRAME_OK", "0"] or len(fields) not in (11, 13) or int(fields[3]) != 224:
        raise RuntimeError(fields)
    if len(fields) == 11:
        fields.extend(["0", "local"])
    return dict(pos=int(fields[2]), vt=int(fields[3]), enc_ms=float(fields[4]), source_seq=int(fields[5]),
                total_completed=int(fields[6]), history_rows=int(fields[7]), age_ms=float(fields[8]),
                wait_ms=float(fields[9]), d2h_ms=float(fields[10]), xfer_ms=float(fields[11]), transport=fields[12])


def measure(session, frames, grammar, args, run):
    root = native.start(session, native.TASK, grammar)
    rows = run["rows"]
    origin = previous_ack = previous_done = perf_counter()
    source = Source(session, frames, origin, 0)
    exact = args.mode == "barrier"
    previous_seq = previous_count = 0
    next_decision = origin
    with native.nullcontext() if exact else source:
        for index in range(args.count):
            if args.decision_hz:
                sleep(max(0, next_decision - perf_counter()))
                next_decision = perf_counter() + 1 / args.decision_hz
            if exact:
                source.send(index)
            else:
                source.wait_after(previous_seq)
            if index:
                session.user(native.OPEN, plain=False)
            row = latch(session, exact)
            ack = perf_counter()
            seq, count = row["source_seq"], row["total_completed"]
            if not previous_seq < seq <= len(source.offers) or not previous_count < count <= seq:
                raise RuntimeError(row)
            done, result = native.step(session)
            row.update(result)
            row.update(index=index + 1, skipped=seq - previous_seq - 1, completed_delta=count - previous_count,
                       ack_interval_ms=(ack - previous_ack) * 1000, wall_ms=(done - previous_done) * 1000,
                       gap_ms=(ack - previous_done) * 1000, source=source.offers[seq - 1]["file"],
                       source_to_done_ms=(done - origin) * 1000 - source.offers[seq - 1]["at_ms"])
            rows.append(row)
            previous_seq, previous_count, previous_ack, previous_done = seq, count, ack, done
    if len(source.offers) > previous_seq:
        session.user(native.OPEN, plain=False)
        run["drain"] = latch(session, True)
        assert run["drain"]["source_seq"] == len(source.offers)
        previous_count = run["drain"]["total_completed"]
    run.update(offers=source.offers, completed=previous_count, unencoded=len(source.offers) - previous_count,
               mem_active_mib=memory(args.cards))
    if exact:
        boundary, _ = session.compact(native.OPEN, plain=False)
        assert boundary == root
    session.end()
    warm = rows[args.warmup:]
    run["summary"] = native.summarize(warm)
    run["summary"]["xfer_ms"] = native.percentiles(row["xfer_ms"] for row in warm)
    run["summary"]["transport"] = rows[0]["transport"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, default=Path("bin/basalt"))
    parser.add_argument("--model", required=True)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--schema", default=Path("../schema.json"), type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--mode", choices=["base", "barrier", "a2", "hd"], required=True)
    parser.add_argument("--count", type=int, default=48)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--decision-hz", type=float, default=0, help="A2/HD latch rate cap; 0 runs unpaced")
    args = parser.parse_args()
    args.cards = os.environ["CUDA_VISIBLE_DEVICES"].split(",")
    if len(args.cards) not in (1, 2) or len(set(args.cards)) != len(args.cards) or not all(
            card.startswith("GPU-") for card in args.cards):
        parser.error("bind one or two distinct checked UUIDs")
    limit = native.BLOCK if args.mode == "base" else 120
    if not 0 <= args.warmup < args.count <= limit:
        parser.error(f"require 0 <= warmup < count <= {limit} for {args.mode}")
    if args.decision_hz and (args.mode not in ("a2", "hd") or not 1 <= args.decision_hz <= native.FPS):
        parser.error("pacing requires A2/HD and 1..24 decisions/s")
    args.gpu_uuid = args.cards[0]
    grammar = json.loads(args.schema.read_text())
    frames = []
    frame_limit = int((args.count / args.decision_hz + 2) * native.FPS) if args.decision_hz else args.count * 5
    for path in sorted(args.input.glob("*.jpg"))[:frame_limit]:
        frame = native.prepare(path, [args.mode])
        frame["size"] = "1024 576"
        if args.mode == "hd":
            with Image.open(path) as source:
                output = io.BytesIO()
                source.resize((1280, 720), Image.Resampling.LANCZOS).save(output, "JPEG", quality=85)
                frame.update(full=output.getvalue(), size="1280 720")
        frames.append(frame)
    if not frames:
        parser.error("empty input")
    cmd = [str(args.engine.resolve()), "--serve", "--model", args.model, "--gpu", "0", "--kv", "int8",
           "--max-context", "32768", "--vision-resident", "1024", "--grammar", "on", "--prompt-cache-root", "64",
           "--ple-io", "ram", "--tail-role-token", "8678", "--reproducible"]
    if len(args.cards) == 2:
        cmd.extend(["--vision-gpu", "1"])
    run = dict(rows=[], blocks=[], cmd=cmd, mode=args.mode, warmup=args.warmup, cards=args.cards,
               decision_hz_cap=args.decision_hz,
               engine_sha256=hashlib.sha256(args.engine.read_bytes()).hexdigest(),
               scripts={path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in (Path(__file__), Path(native.__file__))},
               sources={frame["file"]: hashlib.sha256(frame["full"]).hexdigest() for frame in frames},
               grammar=grammar, task=native.TASK, mem_before_mib=memory(args.cards))
    signal.signal(signal.SIGTERM, native.abort)
    signal.signal(signal.SIGALRM, native.abort)
    try:
        with native.engine(cmd, ",".join(args.cards), args.out.with_suffix(".log"), run) as session:
            if args.mode == "base":
                native.run_speed(session, "base", frames, grammar, args, run)
                run["mem_active_mib"] = memory(args.cards)
            else:
                measure(session, frames, grammar, args, run)
        run["mem_after_mib"] = memory(args.cards)
        if any(row["offloaded"] for row in run["rows"]):
            raise RuntimeError("expert spill")
        run["status"] = "ok"
        print(args.mode, run["summary"], run["mem_active_mib"], flush=True)
    finally:
        args.out.write_text(json.dumps(run, indent=2))


if __name__ == "__main__":
    main()
