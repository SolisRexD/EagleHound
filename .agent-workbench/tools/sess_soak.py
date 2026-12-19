"""Phase 2 soak: 500 frames x 3 token tiers over the SESS engine pipe, COMPACT every 80 frames.

    sess_soak.py ENGINE MODEL.basalt --gpu N [--frames 500] [--out DIR]

Synthetic unique RGB frames at canvas sizes for ~68/122/254 merged tokens. Records per-frame encode/prefill/decode
and wall latency, VRAM every 50 frames, an interrupt probe mid-run, and drift across frame windows.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = json.dumps({"kind": "json_schema", "schema": {"type": "object", "properties": {
    "summary": {"type": "string"}, "changed": {"type": "boolean"}},
    "required": ["summary", "changed"], "additionalProperties": False}}, separators=(",", ":"))
SYSTEM = ("<|im_start|>system\nYou are a real-time visual observer. Output JSON only: summary (one short sentence) "
          "and changed (true if anything moved). " + "Be concise and factual. " * 8 + "<|im_end|>\n<|im_start|>user\n")
CLOSE = "\n<|im_end|>\n<|im_start|>assistant\n"
TIERS = ((224, 126), (480, 270), (672, 378))   # ~68 / 122 / 254 merged tokens


class Engine:
    def __init__(self, cmd, log_path):
        self.log = open(log_path, "w")
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
                                  text=True, bufsize=1)
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError(f"engine exited before READY (see {log_path})")
            if line.startswith("READY"):
                break

    def send(self, line):
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()

    def read(self):
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError("engine exited unexpectedly")
        line = line.rstrip("\n")
        if line.startswith("ERR"):
            raise RuntimeError(line)
        return line

    def payload(self, head, text, plain):
        data = text.encode()
        mark = f" plain=0:{len(data)}" if plain else ""
        self.p.stdin.flush()
        self.p.stdin.buffer.write(f"{head} {len(data)}{mark}\n".encode() + data)
        self.p.stdin.buffer.flush()

    def start(self):
        self.payload(f"SESS_START 8 grammar={SCHEMA}", SYSTEM, False)
        while True:
            f = self.read().split()
            if f[0] == "SESS_READY":
                return int(f[2])

    def frame(self, w, h, rgb):
        data = CLOSE.encode()
        head = f"SESS_FRAME {len(rgb)} 0 {w} {h} {len(data)}"
        t0 = time.monotonic()
        self.p.stdin.flush()
        self.p.stdin.buffer.write(head.encode() + b"\n" + rgb + data)
        self.p.stdin.buffer.flush()
        f = self.read().split()
        assert f[0] == "SESS_FRAME_OK", f
        return int(f[2]), int(f[3]), float(f[4]), (time.monotonic() - t0) * 1000

    def step(self, max_new=48):
        t0 = time.monotonic()
        self.send(f"SESS_STEP {max_new}")
        n = 0
        while True:
            f = self.read().split()
            if f[0] == "T":
                n += 1
            elif f[0] == "SESS_DONE":
                return {"gen": n, "pp_ms": float(f[4]), "dec_ms": float(f[5]),
                        "finish": f[6], "wall_ms": (time.monotonic() - t0) * 1000}

    def compact(self, summary):
        self.payload("SESS_COMPACT", summary, True)
        f = self.read().split()
        assert f[0] == "SESS_COMPACT_OK", f
        return int(f[2]), int(f[3])

    def user(self, text):
        self.payload("SESS_USER", text, True)
        f = self.read().split()
        assert f[0] == "SESS_USER_OK", f

    def end(self):
        self.send("SESS_END")
        f = self.read().split()
        assert f[0] == "SESS_END_OK", f

    def stop(self):
        try:
            self.send("QUIT")
            self.p.wait(timeout=20)
        except Exception:
            self.p.kill()


def frame_rgb(w, h, i):
    base = (i * 7) % 256
    row = bytes(v for x in range(w) for v in ((base + x * 3) % 256, (base + 90) % 256, (base + 180) % 256))
    return row * h


def pct(vals, p):
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, math.ceil(len(s) * p) - 1))]


def vram(gpu):
    out = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits",
                                   "-i", str(gpu)], text=True)
    return int(out.strip())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("engine")
    ap.add_argument("model")
    ap.add_argument("--gpu", type=int, default=0)
    ap.add_argument("--frames", type=int, default=500)
    ap.add_argument("--out", default="E:/Basalt2Flow/bench/results")
    a = ap.parse_args()
    cmd = [a.engine, "--serve", "--model", a.model, "--kv", "int8", "--max-context", "32768",
           "--vision-resident", "1024", "--prompt-cache-root", "64", "--grammar", "on", "--gpu", str(a.gpu)]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    e = Engine(cmd, out / "soak_engine.log")
    report = {"frames_per_tier": a.frames, "compact_every": 80, "tiers": {}}
    try:
        for w, h in TIERS:
            root = e.start()
            recs = []
            vrams = []
            interrupt = None
            for i in range(1, a.frames + 1):
                if i % 80 == 0:
                    e.compact("Recent frames showed gradual color drift; no abrupt motion.")
                pos, nvis, enc_ms, frame_wall = e.frame(w, h, frame_rgb(w, h, i))
                st = e.step()
                recs.append({"frame": i, "pos": pos, "vis": nvis, "enc_ms": enc_ms,
                             "pp_ms": st["pp_ms"], "dec_ms": st["dec_ms"], "gen": st["gen"],
                             "wall_ms": st["wall_ms"] + frame_wall, "finish": st["finish"]})
                if i % 50 == 0:
                    vrams.append(vram(a.gpu))
                if i == 250:
                    e.send("SESS_STEP 512")
                    seen = 0
                    t_send = None
                    while True:
                        f = e.read().split()
                        if f[0] == "T":
                            seen += 1
                            if seen == 4:
                                t_send = time.monotonic()
                                e.send("SESS_INTERRUPT")
                        elif f[0] == "SESS_DONE":
                            interrupt = {"after_tokens": seen, "latency_ms": (time.monotonic() - t_send) * 1000,
                                         "finish": f[6]}
                            break
                    e.user("What changed? Answer in JSON.")
                    st = e.step(64)
                    recs.append({"frame": i, "interrupt_recovery": True, **st})
                if i % 100 == 0:
                    print(f"tier {w}x{h}: {i}/{a.frames}", flush=True)
            steady = [r for r in recs if not r.get("interrupt_recovery")][3:]
            def window(lo, hi):
                vals = [r["wall_ms"] for r in recs if lo <= r["frame"] <= hi and not r.get("interrupt_recovery")]
                return round(pct(vals, 0.5), 1) if vals else None
            tier = {
                "root_len": root,
                "encode_ms": {"p50": round(pct([r["enc_ms"] for r in steady], .5), 1),
                              "p95": round(pct([r["enc_ms"] for r in steady], .95), 1),
                              "p99": round(pct([r["enc_ms"] for r in steady], .99), 1)},
                "pp_ms": {"p50": round(pct([r["pp_ms"] for r in steady], .5), 1),
                          "p95": round(pct([r["pp_ms"] for r in steady], .95), 1)},
                "wall_ms": {"p50": round(pct([r["wall_ms"] for r in steady], .5), 1),
                            "p95": round(pct([r["wall_ms"] for r in steady], .95), 1),
                            "p99": round(pct([r["wall_ms"] for r in steady], .99), 1)},
                "drift": {"frames_2_5": window(2, 5), "frames_45_50": window(45, 50),
                          "frames_480_500": window(480, 500)},
                "vram_mib": {"min": min(vrams), "max": max(vrams)},
                "interrupt": interrupt,
                "json_ok": sum(1 for r in recs if r["finish"] in ("stop", "length")),
                "records": recs,
            }
            report["tiers"][f"{w}x{h}"] = tier
            print(f"tier {w}x{h} done: wall p50={tier['wall_ms']['p50']}ms "
                  f"enc p50={tier['encode_ms']['p50']}ms drift={tier['drift']}", flush=True)
            e.end()
        (out / "soak_phase2.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print("SOAK COMPLETE", flush=True)
    finally:
        e.stop()


if __name__ == "__main__":
    main()