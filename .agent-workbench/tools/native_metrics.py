"""Offline, aggregate-only evaluation of native transcript.jsonl files."""

import argparse
import glob
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

FIELDS = (
    "wall_ms",
    "frame_ack_ms",
    "e2e_ms",
    "jpeg_ms",
    "enc_ms",
    "pp_ms",
    "dec_ms",
    "tok_s",
    "vis_tokens",
    "prompt_tokens",
    "gen",
    "payload_bytes",
)
COUNTS = {"vis_tokens", "prompt_tokens", "gen", "payload_bytes"}
GROUPS = (
    "run",
    "vis_tokens",
    "action",
    "reason",
    "gen_band",
    "prompt_band",
    "changed",
    "wall_over_budget",
)
LATCH = re.compile(r"LATCH\[m=[a-zA-Z_]+ j=([01])(?: a=([a-zA-Z_]+))?\]")
SEQUENCE = re.compile(r"SEQ\(([1-9][0-9]{0,8})\): .+")
DIRECT = (
    "hold=[",
    "tap=[",
    'type="',
    "mouse=(",
    "mrel=(",
    "aim=(",
    "look=(",
    "mhold=[",
    "drag(",
    "click=",
    "scroll=",
    "gp(",
)


def number(value, name):
    if type(value) not in (int, float) or not 0 <= value <= 2**63 - 1:
        return None
    if name in COUNTS and type(value) is not int:
        return None
    if value == 0 and name != "gen":
        return None
    return value


def distribution(values):
    data = sorted(value for value in values if value is not None)
    if not data:
        return {"n": 0, "mean": None, "p50": None, "p95": None, "p99": None, "max": None}

    def percentile(fraction):
        position = (len(data) - 1) * fraction
        lower = math.floor(position)
        delta = data[math.ceil(position)] - data[lower]
        return round(data[lower] + delta * (position - lower), 3)

    return {
        "n": len(data),
        "mean": round(math.fsum(data) / len(data), 3),
        "p50": percentile(0.50),
        "p95": percentile(0.95),
        "p99": percentile(0.99),
        "max": round(data[-1], 3),
    }


def band(value, edges):
    if value is None:
        return None
    lower = 0
    for edge in edges:
        if value < edge:
            return f"{lower}-{edge - 1}"
        lower = edge
    return f"{lower}+"


def action_metrics(action, previous_latch):
    if action is None:
        return {"action": "missing"}
    if not isinstance(action, str):
        return {"action": "other"}
    if not action:
        return {"action": "empty"}
    if match := LATCH.fullmatch(action):
        result = {"action": "latch", "jump_held": match[1] == "1", "has_a": match[2] is not None}
        if previous_latch is not None:
            result["repeat"] = previous_latch == action
        return result
    if match := SEQUENCE.fullmatch(action):
        return {"action": "sequence", "seq_steps": int(match[1])}
    if action.startswith(DIRECT):
        return {"action": "direct"}
    labels = {"noop": "noop", "noop(text)": "noop_text", "KEEP_SEQ": "keep_seq"}
    return {"action": labels.get(action, "other")}


def measure(record, run, previous_latch):
    row = {key: number(record.get(key), key) for key in FIELDS}
    row["invalid"] = [
        key for key in FIELDS if row[key] is None and record.get(key) is not None
        and not (key == "frame_ack_ms" and record[key] == 0)
    ]
    row["run"] = run
    row["gen_band"] = band(row["gen"], (1, 17, 33, 65, 129))
    row["prompt_band"] = band(row["prompt_tokens"], (1024, 2048, 4096, 8192, 16384, 24576))
    changed = record.get("changed")
    row["changed"] = changed if isinstance(changed, bool) else None
    reason = record.get("reason")
    row["reason"] = reason if reason in (None, "stop", "length", "cancel", "error") else "other"
    row.update(action_metrics(record.get("action"), previous_latch))

    if row["pp_ms"] is not None and row["dec_ms"] is not None:
        row["pp_dec_ms"] = row["pp_ms"] + row["dec_ms"]
        if row["e2e_ms"] is not None:
            row["step_remainder_ms"] = row["e2e_ms"] - row["pp_dec_ms"]
            if row["enc_ms"] is not None:
                row["enc_pp_dec_gt_e2e"] = row["enc_ms"] + row["pp_dec_ms"] > row["e2e_ms"]
    if row["wall_ms"] is not None and row["e2e_ms"] is not None:
        row["wall_gap_ms"] = row["wall_ms"] - row["e2e_ms"]
    return row


def read_run(stream, run, warmup, counts, brain):
    previous_id = None
    previous_latch = None
    turns = 0
    for line in stream:
        counts["lines"] += 1
        if not line.strip():
            counts["blank"] += 1
            continue
        try:
            record = json.loads(line.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            counts["malformed"] += 1
            if not line.endswith(b"\n"):
                counts["malformed_tail"] += 1
            previous_latch = None
            continue
        if not isinstance(record, dict):
            counts["non_object"] += 1
            previous_latch = None
            continue
        kind = record.get("type")
        if kind == "brain_order":
            counts["brain_orders"] += 1
            brain.append(number(record.get("brain_ms"), "brain_ms"))
            continue
        if kind not in (None, "turn", "turn_finished") or not any(
            key in record for key in (*FIELDS, "action", "reason")
        ):
            counts["other_events"] += 1
            continue
        turn_id = record.get("turn_id")
        if type(turn_id) is not int or turn_id < 1:
            counts["bad_id"] += 1
            previous_latch = None
            continue
        if previous_id is not None:
            if turn_id <= previous_id:
                counts["non_increasing_id"] += 1
                previous_latch = None
                continue
            if turn_id != previous_id + 1:
                counts["id_gaps"] += 1
                previous_latch = None
        previous_id = turn_id
        turns += 1
        counts["turns"] += 1
        if turns <= warmup:
            counts["warmup"] += 1
            continue
        row = measure(record, run, previous_latch)
        previous_latch = record["action"] if row["action"] == "latch" else None
        yield row


def summarize(rows, budget_ms):
    derived = ("pp_dec_ms", "step_remainder_ms", "wall_gap_ms", "seq_steps")
    stats = {key: distribution(row.get(key) for row in rows) for key in FIELDS + derived}
    wall = [row["wall_ms"] for row in rows if row["wall_ms"] is not None]
    repeats = [row["repeat"] for row in rows if "repeat" in row]
    overlap = [row["enc_pp_dec_gt_e2e"] for row in rows if "enc_pp_dec_gt_e2e" in row]
    actions = Counter(row["action"] for row in rows)
    known = len(rows) - actions["missing"] - actions["empty"] - actions["other"]
    return {
        "turns": len(rows),
        "wall_hz": round(1000 * len(wall) / math.fsum(wall), 4) if wall else None,
        "stats": stats,
        "invalid": Counter(key for row in rows for key in row["invalid"]),
        "reasons": Counter(row["reason"] or "missing" for row in rows),
        "diagnostics": {
            "wall_over_budget": sum(value > budget_ms for value in wall) if wall else None,
            "e2e_over_budget": sum(
                row["e2e_ms"] is not None and row["e2e_ms"] > budget_ms for row in rows
            )
            if stats["e2e_ms"]["n"]
            else None,
            "negative_wall_gap": sum(row.get("wall_gap_ms", 0) < 0 for row in rows),
            "negative_step_remainder": sum(row.get("step_remainder_ms", 0) < 0 for row in rows),
            "enc_pp_dec_comparable": len(overlap),
            "enc_pp_dec_gt_e2e": sum(overlap),
            "zero_gen": sum(row["gen"] == 0 for row in rows),
        },
        "actions": {
            "counts": actions,
            "recognized": known,
            "noop_fraction": (actions["noop"] + actions["noop_text"]) / known if known else None,
            "latch_jump_held": sum(row.get("jump_held", False) for row in rows),
            "latch_has_a": sum(row.get("has_a", False) for row in rows),
            "latch_pairs": len(repeats),
            "latch_repeats": sum(repeats),
            "latch_repeat_fraction": sum(repeats) / len(repeats) if repeats else None,
        },
    }


def evaluate(paths, group_by, warmup=1, budget_ms=200):
    files = []
    totals = Counter()
    brain = []
    rows = []
    for run, path in enumerate(sorted(set(paths)), 1):
        counts = Counter()
        try:
            with path.open("rb") as stream:
                rows.extend(read_run(stream, run, warmup, counts, brain))
        except OSError:
            counts["read_error"] += 1
        if not counts["lines"] and not counts["read_error"]:
            counts["empty"] += 1
        if not counts["turns"]:
            counts["no_turns"] += 1
        files.append({"run": run, **counts})
        totals.update(counts)
    groups = defaultdict(list)
    for row in rows:
        wall = row["wall_ms"]
        row["wall_over_budget"] = wall > budget_ms if wall is not None else None
        groups[tuple(row[key] for key in group_by)].append(row)
    return {
        "schema_version": 1,
        "warmup_per_file": warmup,
        "budget_ms": budget_ms,
        "group_by": group_by,
        "files": files,
        "input": totals,
        "brain_ms": distribution(brain),
        "overall": summarize(rows, budget_ms),
        "groups": [
            {"key": dict(zip(group_by, key)), **summarize(batch, budget_ms)}
            for key, batch in groups.items()
        ],
    }


def show(*values):
    return "/".join("-" if value is None else f"{value:.2f}" for value in values)


def percentiles(stats):
    return show(*(stats[key] for key in ("p50", "p95", "p99")))


def print_table(report):
    print(f"files={len(report['files'])}  input={dict(report['input'])}")
    print(
        "group | turns | wall n | Hz | wall P50/P95/P99 | e2e P50/P95/P99 | "
        f"P50 jpeg/enc/pp/dec | P50 remainder/gap | wall > {report['budget_ms']} ms"
    )
    for item in [report["overall"], *report["groups"]]:
        stats = item["stats"]
        name = ",".join(
            f"{key}={value if value is not None else '-'}"
            for key, value in item.get("key", {}).items()
        )
        stages = show(*(stats[key]["p50"] for key in ("jpeg_ms", "enc_ms", "pp_ms", "dec_ms")))
        print(
            name or "overall",
            item["turns"],
            stats["wall_ms"]["n"],
            show(item["wall_hz"]),
            percentiles(stats["wall_ms"]),
            percentiles(stats["e2e_ms"]),
            stages,
            show(stats["step_remainder_ms"]["p50"], stats["wall_gap_ms"]["p50"]),
            item["diagnostics"]["wall_over_budget"] if stats["wall_ms"]["n"] else "-",
            sep=" | ",
        )
    for key in ("invalid", "reasons", "diagnostics", "actions"):
        print(key, json.dumps(report["overall"][key], allow_nan=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs",
        nargs="*",
        default=["runs/native_*/transcript.jsonl"],
        help="files, individual run directories or quoted globs",
    )
    parser.add_argument(
        "--group-by",
        default="vis_tokens,action",
        help="comma-separated fields from " + ", ".join(GROUPS),
    )
    parser.add_argument("--warmup", type=int, default=1, help="initial turns excluded per file")
    parser.add_argument("--budget-ms", type=int, default=200)
    parser.add_argument("--json", action="store_true", help="print only aggregate JSON")
    args = parser.parse_args()
    group_by = args.group_by.split(",")
    if not set(group_by) <= set(GROUPS) or len(group_by) != len(set(group_by)):
        parser.error("invalid or duplicate group field")
    if args.warmup < 0 or args.budget_ms <= 0:
        parser.error("warmup must be nonnegative and budget-ms must be positive")
    paths = set()
    for pattern in args.inputs:
        matches = glob.glob(pattern)
        if not matches:
            parser.error("input pattern matched no files")
        for match in matches:
            path = Path(match)
            paths.add((path / "transcript.jsonl" if path.is_dir() else path).resolve())
    report = evaluate(paths, group_by, args.warmup, args.budget_ms)
    if args.json:
        print(json.dumps(report, allow_nan=False))
    else:
        print_table(report)
    return 0 if report["overall"]["turns"] and not report["input"]["read_error"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
