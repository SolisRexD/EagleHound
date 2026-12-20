"""Run at the Basalt checkout root, one engine process per invocation.

  python route_a_bench.py --engine bin/basalt --model "$PACK" --gpu-uuid "$GPU_UUID" \
    --input ../jpg --schema ../schema.json --modes base,a2,a2,base --count 48 --out abba.json

--questions is a UTF-8 JSON array, e.g.
  [{"id":"side","frames":["0001.jpg","0002.jpg"],"question":"Where is the target now?",
    "options":["left","right","absent"],"answer":"B","kind":"location"}]
Frames are ordered filenames under --input; one frame is valid. Options are A..Z in
array order. Replace options/answer with bbox=[x0,y0,x1,y1] in normalized full-view
coordinates to score a predicted click. Every question gets a fresh session and one
visual packet: base uses the final pair (duplicate a still), a1 the final full view
and center detail, a2/solo the 24 Hz history with a barrier on the final frame.
This compares the deployed budgets, NOT equal amounts of temporal evidence. QA runs
after all speed trials and never contributes to timings. --count 0 selects QA only.

Pair and solo rates count completed packets, not individual grids. a2 completion
frequency uses differences of the engine completion counter over ACK intervals,
not source sequence numbers, submitted frames or STEP throughput. All wall times
exclude offline JPEG preparation. P50 is the median and P95 the nearest sorted index.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import threading
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from string import ascii_uppercase
from time import perf_counter, sleep

from PIL import Image

sys.path.insert(0, str(Path.cwd()))
from serve.engine.process_sess import SessClient


OPEN = "\n<|im_start|>user\n"
CLOSE = "\n<|im_end|>\n<|im_start|>assistant\n"
TASK = ("Use the most recent visual observation to choose one short game action as JSON. "
        "m is move (L, R, U, DN, S), j is jump (0 or 1), a is special action (N for none). "
        "Stay still if the view is unclear. " + "Answer in JSON only. " * 6)
QA_TASK = ("Answer the multiple choice question about the visual observation. Choose the single best "
           "option based only on visible evidence. Judge position in the full view, not in a zoomed "
           "detail. If a full view is followed by a center crop, they depict the same instant. "
           "For motion questions use the chronological order of the views. Return only the uppercase "
           "letter corresponding to the chosen option. Do not explain your answer.")
POINT_TASK = ("Find the requested GUI target in the full screenshot. Return a JSON object with integer "
              "fields x and y for ONE click inside the target. Use normalized coordinates 0..1000. "
              "The top-left corner is (0,0); the bottom-right is (1000,1000). If there are two views, "
              "the second is a center crop of the first. Always return coordinates in the FULL screenshot, "
              "not in the crop. Do not execute the instruction or explain your answer.")
FPS = 24
BLOCK = 80


def start(sess, task, grammar):
    prompt = "<|im_start|>system\n" + task + "<|im_end|>" + OPEN
    root = sess.start(prompt, grammar, max_new=1)
    if root <= 0:
        raise RuntimeError("SESS_START did not create a root checkpoint")
    return root


def prepare(path, modes):
    def jpeg(image):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()

    source = path.read_bytes()
    frame = {"file": path.name, "digest": hashlib.sha256(source).hexdigest(), "full": source}
    with Image.open(io.BytesIO(source)) as image:
        if image.format != "JPEG" or image.size != (1024, 576) or image.mode != "RGB":
            raise ValueError(f"{path}: expected RGB JPEG 1024x576")
        image.load()
        if "base" in modes:
            frame["base"] = jpeg(image.resize((672, 352), Image.Resampling.LANCZOS))
        if "a1" in modes:
            frame["wide"] = jpeg(image.resize((448, 192), Image.Resampling.LANCZOS))
            frame["crop"] = jpeg(image.crop((320, 112, 704, 464)))
    return frame


def send_pair(sess, mode, previous, current, prefix):
    if mode == "base":
        sess.frame_pair_send(previous["base"], current["base"], 672, 352, CLOSE, pre_text=prefix, fmt=1)
    else:
        sess.frame_pair_send(current["wide"], current["crop"], 448, 192, CLOSE, pre_text=prefix, fmt=41)


def pair_ack(sess, mode):
    pos, tokens, enc = sess.frame_pair_recv()
    if tokens != (231 if mode == "base" else 216):
        raise RuntimeError(f"{mode}: unexpected vt={tokens}")
    return {"pos": pos, "vt": tokens, "enc_ms": enc}


def send_binary(sess, header, payload):
    with sess._lock:
        sess._in.flush()
        sess._in.buffer.write(header.encode("ascii") + b"\n" + payload)
        sess._in.buffer.flush()


def offer(sess, image):
    send_binary(sess, f"SESS_FRAME {len(image)} 42 1024 576 0", image)


def latch(sess, barrier=False):
    post = CLOSE.encode("utf-8")
    send_binary(sess, f"SESS_FRAME 0 {44 if barrier else 43} 1 1 {len(post)}", post)
    fields = sess._read()
    if fields[:2] != ["SESS_FRAME_OK", "0"] or len(fields) != 11:
        raise RuntimeError(f"unexpected latch reply: {fields}")
    return {"pos": int(fields[2]), "vt": int(fields[3]), "enc_ms": float(fields[4]),
            "source_seq": int(fields[5]), "total_completed": int(fields[6]), "history_rows": int(fields[7]),
            "age_ms": float(fields[8]), "wait_ms": float(fields[9]), "d2h_ms": float(fields[10])}


class Producer:
    def __init__(self, sess, frames, origin, first):
        self.sess, self.frames, self.origin = sess, frames, origin
        self.first = first
        self.offers = []
        self.halt = threading.Event()
        self.written = 0
        self.ready = threading.Condition()
        self.worker = threading.Thread(target=self.run, name="offers-24hz", daemon=True)
        self.error = None

    def send(self, index):
        frame = self.frames[index % len(self.frames)]
        begin = perf_counter()
        self.offers.append({"index": index, "file": frame["file"], "at_ms": (begin - self.origin) * 1000})
        offer(self.sess, frame["full"])
        self.offers[-1]["write_ms"] = (perf_counter() - begin) * 1000
        return begin

    def run(self):
        try:
            deadline = perf_counter()
            while not self.halt.wait(max(0, deadline - perf_counter())):
                sent = self.send(self.first + self.written)
                with self.ready:
                    self.written += 1
                    self.ready.notify()
                deadline = max(deadline + 1 / FPS, sent + .99 / FPS)
                if perf_counter() >= deadline:
                    deadline = perf_counter() + 1 / FPS
        except Exception as error:
            with self.ready:
                self.error = error
                self.ready.notify()

    def wait_after(self, seq):
        with self.ready:
            if not self.ready.wait_for(lambda: self.written > seq or self.error, timeout=10):
                raise TimeoutError("no fresh offer")
            if self.error:
                raise RuntimeError("24 Hz offer failed") from self.error

    def __enter__(self):
        self.worker.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.halt.set()
        self.worker.join(timeout=3)
        if exc_type is None:
            if self.worker.is_alive():
                raise TimeoutError("offer blocked in the engine pipe")
            if self.error:
                raise RuntimeError("24 Hz offer failed") from self.error


def step(sess, prefetch=None, mid_ms=0):
    sess.step_send(64, temperature=0)
    if prefetch and mid_ms:
        sleep(mid_ms / 1000)
        prefetch()
    ids = []
    while True:
        fields = sess.step_line()
        if fields[0] == "SESS_DONE":
            break
        if fields[0] != "T":
            raise RuntimeError(f"unexpected STEP reply: {fields}")
        ids.append(int(fields[1]))
        if prefetch and not mid_ms and len(ids) == 1:
            prefetch()
    done = perf_counter()
    if not ids or fields[6] != "stop":
        raise RuntimeError(f"incomplete reply: {fields}, ids={ids}")
    return done, {"ids": ids, "done": fields, "gen": int(fields[2]), "prompt": int(fields[3]),
                  "pp_ms": float(fields[4]), "dec_ms": float(fields[5]), "reused": int(fields[9]),
                  "hits": int(fields[10]), "lookups": int(fields[11]), "read": int(fields[15]),
                  "offloaded": int(fields[16]), "windows": int(fields[17])}


def percentiles(values):
    ordered = sorted(values)
    return [round(statistics.median(ordered), 3), round(ordered[round(.95 * (len(ordered) - 1))], 3)]


def rate(count, elapsed_ms):
    return round(1000 * count / elapsed_ms, 3) if elapsed_ms > 0 else None


def summarize(rows):
    def total(field):
        return sum(row[field] for row in rows)

    keys = ("wall_ms", "gap_ms", "enc_ms", "pp_ms", "dec_ms", "source_to_done_ms", "vt",
            "age_ms", "wait_ms", "d2h_ms", "history_rows", "skipped")
    summary = {key: percentiles(row[key] for row in rows) for key in keys if key in rows[0]}
    for phase, field in (("pp", "read"), ("dec", "gen")):
        elapsed = phase + "_ms"
        rates = [rate(row[field], row[elapsed]) for row in rows if row[elapsed] > 0]
        summary[phase + "_tok_s"] = rate(total(field), total(elapsed))
        summary[phase + "_tok_s_p50_p95"] = percentiles(rates) if rates else None
    summary.update(turns=len(rows), hz=rate(len(rows), total("wall_ms")),
                   vit_hz=rate(total("completed_delta"), total("ack_interval_ms")),
                   completed=total("completed_delta"), ack_window_ms=total("ack_interval_ms"),
                   hits=total("hits"), lookups=total("lookups"), offloaded=total("offloaded"))
    return summary


def run_speed(sess, mode, frames, grammar, args, run):
    root = start(sess, TASK, grammar)
    rows, blocks = run["rows"], run["blocks"]
    run["root"] = root
    origin = previous_done = previous_ack = perf_counter()
    first = 0
    for offset in range(0, args.count, BLOCK):
        if offset:
            checkpoint, pos = sess.compact(OPEN, plain=False)
            if checkpoint != root or not root < pos < 2048:
                raise RuntimeError(f"unexpected COMPACT: {checkpoint} {pos}")
        length = min(BLOCK, args.count - offset)
        producer = Producer(sess, frames, origin, first)
        offers = producer.offers
        block = {"offset": offset, "offers": offers}
        blocks.append(block)

        def pair(local):
            index = offset + local
            previous = frames[index % len(frames)]
            current = frames[(index + 1) % len(frames)]
            prefix = OPEN if local else ""
            stamp = perf_counter()
            send_pair(sess, mode, previous, current, prefix)
            offers.append({"index": index + 1, "file": current["file"], "at_ms": (stamp - origin) * 1000,
                           "write_ms": (perf_counter() - stamp) * 1000})

        previous_seq = previous_count = 0
        with producer if mode == "a2" else nullcontext():
            if mode in ("base", "a1"):
                pair(0)
            for local in range(length):
                signal.alarm(120)
                prefetch = None
                if mode in ("base", "a1"):
                    row = pair_ack(sess, mode)
                    row.update(source_seq=local + 1, total_completed=local + 1)
                    if local + 1 < length:
                        prefetch = partial(pair, local + 1)
                else:
                    if mode == "solo":
                        producer.send(offset + local)
                    else:
                        producer.wait_after(previous_seq)
                    if local:
                        sess.user(OPEN, plain=False)
                    row = latch(sess, barrier=mode == "solo")
                ack = perf_counter()
                seq, completed = row["source_seq"], row["total_completed"]
                if not previous_seq < seq <= len(offers) or not previous_count < completed <= seq:
                    raise RuntimeError(f"nonmonotonic or unknown completion: {row}")
                if mode == "solo" and seq != local + 1:
                    raise RuntimeError(f"wrong serial latch: {row}")
                mid_ms = min(rows[-1]["pp_ms"] / 2, 40) if prefetch and local else 0
                done, result = step(sess, prefetch, mid_ms)
                row.update(result)
                row.update(index=offset + local + 1, block=len(blocks), mid_ms=mid_ms,
                           source=offers[seq - 1]["file"], skipped=seq - previous_seq - 1,
                           completed_delta=completed - previous_count, ack_interval_ms=(ack - previous_ack) * 1000,
                           wall_ms=(done - previous_done) * 1000, gap_ms=(ack - previous_done) * 1000,
                           source_to_done_ms=(done - origin) * 1000 - offers[seq - 1]["at_ms"])
                rows.append(row)
                previous_done, previous_ack = done, ack
                previous_seq, previous_count = seq, completed
        if mode == "a2" and previous_seq < len(offers):
            sess.user(OPEN, plain=False)
            block["drain"] = latch(sess, barrier=True)
            if block["drain"]["source_seq"] != len(offers):
                raise RuntimeError("final barrier did not catch up")
            previous_count = block["drain"]["total_completed"]
        block.update(submitted=len(offers), completed=previous_count, unencoded=len(offers) - previous_count,
                     unused_completed=previous_count - length)
        first += len(offers)
        if len(offers) > 1:
            block["submit_hz"] = rate(len(offers) - 1, offers[-1]["at_ms"] - offers[0]["at_ms"])
    run["gpu_active"] = gpu_info(args.gpu_uuid)
    sess.end()
    run["summary"] = summarize(rows[args.warmup:])
    run["all_turns"] = {key: sum(block[key] for block in blocks)
                        for key in ("submitted", "completed", "unencoded", "unused_completed")}
    run["all_turns"]["offloaded"] = sum(row["offloaded"] for row in rows)


def ask(sess, mode, frames, item, tokenizer):
    prompt = item["question"]
    if "bbox" in item:
        grammar = {"kind": "json_schema", "schema": {"type": "object", "additionalProperties": False,
                   "required": ["x", "y"], "properties": {axis: {"type": "integer"} for axis in ("x", "y")}}}
        start(sess, POINT_TASK, grammar)
    else:
        labels = ascii_uppercase[:len(item["options"])]
        grammar = {"kind": "gbnf", "bnf": "root ::= " + " | ".join(json.dumps(label) for label in labels)}
        start(sess, QA_TASK, grammar)
        prompt += "\n" + "\n".join(f"{label}. {option}" for label, option in zip(labels, item["options"]))
    sess.compact("<|im_start|>user\n", plain=False)
    sess.user(prompt + "\n")
    if mode in ("base", "a1"):
        send_pair(sess, mode, frames[-2] if len(frames) > 1 else frames[0], frames[-1], "")
        row = pair_ack(sess, mode)
    else:
        stamps = []
        for frame in frames:
            if stamps:
                sleep(max(0, stamps[-1] + 1 / FPS - perf_counter()))
            stamps.append(perf_counter())
            offer(sess, frame["full"])
        row = latch(sess, barrier=True)
        row["offer_ms"] = [(stamp - stamps[0]) * 1000 for stamp in stamps]
        if row["source_seq"] != len(frames):
            raise RuntimeError(f"QA missed final frame: {row}")
    if "bbox" not in item:
        sess.user("<think></think>", plain=False, keep_stop=True)
    _, answer = step(sess)
    sess.end()
    text = tokenizer.decode(answer["ids"])
    letter = text.strip().removesuffix("<|im_end|>").removesuffix("<|endoftext|>").strip()
    if "bbox" in item:
        point = json.loads(letter)
        left, top, right, bottom = item["bbox"]
        horizontal, vertical = (point[axis] / 1000 for axis in ("x", "y"))
        distance = ((horizontal - (left + right) / 2) ** 2 + (vertical - (top + bottom) / 2) ** 2) ** .5
        return {**row, **answer, "text": text, "choice": point, "distance": distance,
                "correct": left <= horizontal <= right and top <= vertical <= bottom}
    choice = item["options"][labels.index(letter)] if len(letter) == 1 and letter in labels else None
    return {**row, **answer, "text": text, "choice": choice, "correct": letter == item["answer"]}


def gpu_info(uuid):
    fields = "uuid,pci.bus_id,name,driver_version,power.limit,memory.total,memory.used"
    values = subprocess.check_output(["nvidia-smi", "-i", uuid, "--query-gpu=" + fields,
                                      "--format=csv,noheader,nounits"], text=True, timeout=10).strip()
    if "\n" in values or not values.startswith("GPU-"):
        raise ValueError("expected one physical GPU")
    return dict(zip(fields.split(","), (value.strip() for value in values.split(",")), strict=True))


@contextmanager
def engine(cmd, uuid, log_path, evidence):
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=uuid, NO_PROXY="127.0.0.1,localhost,10.13.0.9")
    with log_path.open("w", encoding="utf-8") as log:
        started = perf_counter()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                text=True, encoding="utf-8", bufsize=1, env=env)
        try:
            signal.alarm(1200)
            for line in iter(proc.stdout.readline, ""):
                log.write(line)
                if line.startswith("READY"):
                    break
            else:
                raise RuntimeError(f"engine exited before READY (see {log_path})")
            log.flush()
            evidence["startup_s"] = perf_counter() - started
            signal.alarm(120)
            client = SessClient(proc.stdin, threading.Lock(), proc.stdout.readline)
            yield client
            client._send("QUIT")
            if proc.wait(timeout=30) != 0:
                raise RuntimeError(f"nonzero engine exit (see {log_path})")
        finally:
            signal.alarm(0)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            evidence["returncode"] = proc.returncode
            proc.stdout.close()
            proc.stdin.close()


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("engine", "model", "input", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--gpu-uuid", required=True)
    parser.add_argument("--modes", default="base,a1,a2,solo", help="comma-separated, repetitions preserved")
    parser.add_argument("--schema", type=Path, default=Path("../schema.json"), help="Latch grammar JSON")
    parser.add_argument("--questions", type=Path)
    parser.add_argument("--count", type=int, default=48, help="total turns per mode including warmup")
    parser.add_argument("--warmup", type=int, help="drop first N turns per mode (default min(3, count-1))")
    parser.add_argument("--label", default="", help="revision/build identifier recorded with the executable hash")
    args = parser.parse_args()
    args.modes = [name.strip() for name in args.modes.split(",")]
    if not set(args.modes) <= {"base", "a1", "a2", "solo"}:
        parser.error("--modes entries must be base,a1,a2,solo")
    if args.count < 0 or not args.count and not args.questions:
        parser.error("use a positive --count or pass --questions")
    if args.warmup is None:
        args.warmup = max(0, min(3, args.count - 1))
    if not 0 <= args.warmup < max(1, args.count):
        parser.error("--warmup must leave a measured turn")
    if not re.fullmatch("GPU-[0-9A-Fa-f-]+", args.gpu_uuid):
        parser.error("--gpu-uuid must specify one GPU UUID")
    if args.out.suffix == ".log":
        parser.error("--out is a JSON file, not the sidecar log")
    return args


def abort(signum, frame):
    raise TimeoutError(f"engine timeout or termination signal {signum}")


def main():
    args = arguments()
    grammar = json.loads(args.schema.read_text(encoding="utf-8")) if args.count else None
    questions = json.loads(args.questions.read_text(encoding="utf-8")) if args.questions else []
    paths = sorted((path for path in args.input.iterdir() if path.suffix.lower() in (".jpg", ".jpeg")),
                   key=lambda path: re.sub(r"\d+", lambda match: match.group().zfill(16), path.name))
    selected = paths[:max(args.count + 1, args.count * 4 if "a2" in args.modes else 0)] if args.count else []
    if args.count and not selected or args.questions and not questions:
        raise ValueError("no benchmark frames or questions")
    names = {path.name for path in paths}
    needed = {path.name for path in selected}
    for item in questions:
        if "bbox" in item:
            left, top, right, bottom = item["bbox"]
            valid = 0 <= left < right <= 1 and 0 <= top < bottom <= 1
        else:
            size = len(item["options"])
            valid = 2 <= size <= 26 and item["answer"] in list(ascii_uppercase[:size])
        if not item["frames"] or not set(item["frames"]) <= names or not item["question"] or not valid:
            raise ValueError(f"invalid frames/question/options/answer: {item}")
        needed.update(item["frames"])
    images = {path.name: prepare(path, args.modes) for path in paths if path.name in needed}
    frames = [images[path.name] for path in selected]
    if questions:
        from serve.engine.modelfile import ModelFile, tokenizer_files
        from serve.server import tokenizer_of
        tokenizer = tokenizer_of(tokenizer_files(ModelFile(str(args.model))))
    cmd = [str(args.engine.resolve()), "--serve", "--model", str(args.model), "--gpu", "0", "--kv", "int8",
           "--max-context", "32768", "--vision-resident", "1024", "--grammar", "on", "--prompt-cache-root", "64",
           "--ple-io", "ram", "--tail-role-token", "8678", "--reproducible"]
    result = {"cmd": cmd, "argv": sys.argv, "label": args.label, "modes": args.modes, "count": args.count,
              "warmup": args.warmup, "grammar": grammar, "task": TASK, "qa_task": QA_TASK, "fps": FPS,
              "engine_sha256": hashlib.sha256(args.engine.read_bytes()).hexdigest(),
              "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "sources": {name: frame["digest"] for name, frame in images.items()},
              "speed_frames": [frame["file"] for frame in frames], "gpu_before": gpu_info(args.gpu_uuid),
              "questions": questions, "point_task": POINT_TASK, "runs": [], "qa": [], "status": "running"}
    args.out.parent.mkdir(parents=True, exist_ok=True)

    def save():
        temp = args.out.with_name(args.out.name + ".tmp")
        temp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(args.out)

    signal.signal(signal.SIGTERM, abort)
    signal.signal(signal.SIGALRM, abort)
    save()
    try:
        with engine(cmd, args.gpu_uuid, args.out.with_suffix(".log"), result) as sess:
            for mode in args.modes if args.count else []:
                run = {"mode": mode, "rows": [], "blocks": []}
                result["runs"].append(run)
                run_speed(sess, mode, frames, grammar, args, run)
                print(mode, run["summary"], run["all_turns"], flush=True)
                save()
            for mode in args.modes if questions else []:
                trial = {"mode": mode, "answers": []}
                result["qa"].append(trial)
                for index, item in enumerate(questions):
                    signal.alarm(120)
                    answer = ask(sess, mode, [images[name] for name in item["frames"]], item, tokenizer)
                    answer.update(id=item.get("id", index), index=index)
                    trial["answers"].append(answer)
                    print(mode, answer["id"], repr(answer["text"]), answer["choice"], answer["correct"], flush=True)
                trial["correct"] = sum(answer["correct"] for answer in trial["answers"])
                save()
        result["status"] = "ok"
    except BaseException as error:
        result.update(status="failed", error=repr(error))
        raise
    finally:
        save()
    result["gpu_after"] = gpu_info(args.gpu_uuid)
    save()


if __name__ == "__main__":
    main()
