import io
import json
import runpy
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / ".agent-workbench" / "tools" / "native_metrics.py"
metrics = runpy.run_path(str(TOOL))


def lines(*records):
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


@pytest.fixture
def evaluate(monkeypatch):
    def run(*logs, group_by=("vis_tokens", "action"), **options):
        inputs = {Path(str(index)): log for index, log in enumerate(logs)}
        monkeypatch.setattr(Path, "open", lambda path, mode: io.BytesIO(inputs[path]))
        return metrics["evaluate"](inputs, group_by, **options)

    return run


def test_per_file_warmup_weighted_cadence_and_signed_differences(evaluate):
    warm = {"turn_id": 1, "wall_ms": 999, "e2e_ms": 900}
    report = evaluate(
        lines(
            warm,
            {"turn_id": 2, "wall_ms": 100, "e2e_ms": 90, "enc_ms": 30, "pp_ms": 50, "dec_ms": 20},
            {"turn_id": 3, "wall_ms": 200, "e2e_ms": 210, "pp_ms": 190, "dec_ms": 30},
        ),
        lines(warm, {"turn_id": 2, "wall_ms": 300, "e2e_ms": 100, "pp_ms": 55}),
        group_by=("wall_over_budget",),
    )
    assert report["input"]["warmup"] == 2
    total = report["overall"]
    assert total["wall_hz"] == 5
    assert total["stats"]["wall_ms"] == {
        "n": 3,
        "mean": 200,
        "p50": 200,
        "p95": 290,
        "p99": 298,
        "max": 300,
    }
    assert total["stats"]["step_remainder_ms"]["n"] == 2
    assert total["stats"]["step_remainder_ms"]["p50"] == 5
    assert total["stats"]["wall_gap_ms"]["p50"] == 10
    assert total["diagnostics"]["negative_step_remainder"] == 1
    assert total["diagnostics"]["negative_wall_gap"] == 1
    assert total["diagnostics"]["enc_pp_dec_gt_e2e"] == 1
    assert total["diagnostics"]["wall_over_budget"] == 1
    assert [group["turns"] for group in report["groups"]] == [2, 1]


def test_legacy_turns_no_inferred_cadence_and_separate_brain_orders(evaluate):
    report = evaluate(
        lines(
            {"type": "brain_order", "brain_ms": 1600},
            {"turn_id": 1, "e2e_ms": 50, "ts": "00:00:01"},
            {"turn_id": 2, "e2e_ms": 60, "ts": "00:00:02", "reason": "length"},
            {"turn_id": 3, "e2e_ms": 12, "action": "", "reason": "cancel", "gen": 0},
        ),
        warmup=0,
    )
    assert report["brain_ms"]["mean"] == 1600
    assert report["overall"]["turns"] == 3
    assert report["overall"]["wall_hz"] is None
    assert report["overall"]["stats"]["wall_ms"]["p99"] is None
    assert report["overall"]["diagnostics"]["wall_over_budget"] is None
    assert report["overall"]["diagnostics"]["zero_gen"] == 1
    assert report["overall"]["reasons"] == {"missing": 1, "length": 1, "cancel": 1}
    assert report["overall"]["actions"]["noop_fraction"] is None
    assert report["groups"][0]["key"] == {"vis_tokens": None, "action": "missing"}
    assert report["groups"][1]["key"]["action"] == "empty"


def test_frame_ack_excludes_legacy_and_text_only_turns(evaluate):
    report = evaluate(
        lines(
            {"turn_id": 1, "wall_ms": 100},
            {"turn_id": 2, "wall_ms": 110, "frame_ack_ms": 0},
            {"turn_id": 3, "wall_ms": 80, "frame_ack_ms": 0.75},
        ),
        warmup=0,
    )
    assert report["overall"]["stats"]["frame_ack_ms"]["n"] == 1
    assert report["overall"]["stats"]["frame_ack_ms"]["p50"] == 0.75
    assert not report["overall"]["invalid"]


def test_empty_interrupted_and_mixed_jsonl(evaluate):
    report = evaluate(
        b"",
        b"\xef\xbb\xbf"
        + lines({"turn_id": 1, "wall_ms": 88})
        + b"\r\n\xff\n[]\n"
        + lines(
            {"type": "error"},
            {"turn_id": False, "e2e_ms": 1},
            {"turn_id": 1, "wall_ms": 1},
            {"turn_id": 4, "wall_ms": 120},
        )
        + b'{"turn_id":5,',
        b'{"turn_id":1,"wall_ms":110}',
        warmup=0,
    )
    counts = report["input"]
    for key in (
        "empty",
        "no_turns",
        "blank",
        "malformed_tail",
        "non_object",
        "other_events",
        "bad_id",
        "non_increasing_id",
        "id_gaps",
    ):
        assert counts[key] == 1
    assert counts["malformed"] == 2
    assert report["overall"]["turns"] == 3
    assert report["overall"]["stats"]["wall_ms"]["p50"] == 110


def test_reject_invalid_measurements_independently(evaluate):
    report = evaluate(
        lines(
            {
                "turn_id": 1,
                "wall_ms": 0,
                "e2e_ms": True,
                "pp_ms": float("inf"),
                "vis_tokens": "120",
            },
            {
                "turn_id": 2,
                "wall_ms": -1,
                "e2e_ms": 80,
                "pp_ms": float("nan"),
                "dec_ms": 0,
                "gen": 1.5,
            },
            {
                "turn_id": 3,
                "wall_ms": None,
                "e2e_ms": 100,
                "vis_tokens": 120,
                "gen": 16,
                "prompt_tokens": 2048,
            },
        ),
        group_by=("vis_tokens", "gen_band", "prompt_band"),
        warmup=0,
    )
    assert report["overall"]["invalid"] == {
        "wall_ms": 2,
        "e2e_ms": 1,
        "pp_ms": 2,
        "vis_tokens": 1,
        "dec_ms": 1,
        "gen": 1,
    }
    assert report["overall"]["stats"]["e2e_ms"]["p50"] == 90
    assert report["groups"][1]["key"] == {
        "vis_tokens": 120,
        "gen_band": "1-16",
        "prompt_band": "2048-4095",
    }
    json.dumps(report, allow_nan=False)


def test_action_descriptions_do_not_bridge_gaps_or_files(evaluate):
    latch = "LATCH[m=L j=1 a=A]"
    report = evaluate(
        lines(
            {"turn_id": 1, "action": latch},
            {"type": "brain_order"},
            {"turn_id": 2, "action": latch},
            {"turn_id": 3, "action": "LATCH[m=S j=0]"},
            {"turn_id": 5, "action": latch},
        ),
        lines(
            {"turn_id": 1, "action": latch},
            {"turn_id": 2, "action": "noop"},
            {"turn_id": 3, "action": "noop(text)"},
            {"turn_id": 4, "action": "KEEP_SEQ"},
            {"turn_id": 5, "action": "SEQ(2): wait(10ms) -> wait(20ms)"},
            {"turn_id": 6, "action": "hold=[left] "},
            {"turn_id": 7, "action": {"m": "L"}},
        ),
        warmup=0,
    )
    actions = report["overall"]["actions"]
    assert actions["recognized"] == 10
    assert actions["noop_fraction"] == 0.2
    assert actions["latch_jump_held"] == actions["latch_has_a"] == 4
    assert actions["latch_pairs"] == 2
    assert actions["latch_repeat_fraction"] == 0.5
    assert report["overall"]["stats"]["seq_steps"]["mean"] == 2


def test_cli_json_redacts_content_and_deduplicates_inputs(monkeypatch, capsys):
    marker = "PRIVATE_TEST_VALUE"
    data = lines(
        {
            "turn_id": 1,
            "action": f'type="{marker}"',
            "summary": marker,
            "think": marker,
            "reason": marker,
        },
        {"turn_id": 2, "action": marker, "vis_tokens": marker, "changed": marker},
        {"type": "brain_order", "order": marker},
    )
    monkeypatch.setattr(sys, "argv", ["metrics", "--json", "--warmup", "0", marker, marker])
    monkeypatch.setattr("glob.glob", lambda pattern: [marker])
    monkeypatch.setattr(Path, "open", lambda path, mode: io.BytesIO(data))
    assert metrics["main"]() == 0
    output = capsys.readouterr()
    assert marker not in output.out + output.err
    assert json.loads(output.out)["overall"]["turns"] == 2


def test_cli_empty_input_yields_diagnostics_and_failure(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["metrics", "--json"])
    monkeypatch.setattr("glob.glob", lambda pattern: ["empty"])
    monkeypatch.setattr(Path, "open", lambda path, mode: io.BytesIO())
    assert metrics["main"]() == 1
    assert json.loads(capsys.readouterr().out)["input"]["empty"] == 1
