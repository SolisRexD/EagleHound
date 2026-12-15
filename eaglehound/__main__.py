"""Composition root. Run from a checkout with python -m eaglehound."""

import argparse
import hashlib
import json
import math
import os
import subprocess
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

from .experiment import Experiment, Task
from .harness import run
from .model import ModelError, Reply, ResponsesModel

ROOT = Path(__file__).resolve().parents[1]


class Demo:
    name = "scripted-demo"

    def __init__(self, path: Path):
        self.actions = iter(json.loads(path.read_text(encoding="utf8")))

    def complete(self, instructions, context, png, timeout):
        action = next(self.actions, None)
        if action is None:
            raise ModelError("Out of scripted actions")
        return Reply(json.dumps(action), self.name)


def revision():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="EagleHound · embodied search")
    parser.add_argument("--demo", action="store_true", help="Run an offline scripted smoke test")
    parser.add_argument("--model", default=os.getenv("EAGLEHOUND_MODEL"))
    parser.add_argument("--base-url", default=os.getenv("EAGLEHOUND_BASE_URL"))
    tasks = parser.add_mutually_exclusive_group()
    tasks.add_argument("--task", help="Free-text, unscored task")
    tasks.add_argument("--task-file", type=Path, help="Annotated task JSON for the selected scene")
    parser.add_argument("--prompt", type=Path, help="Override the selected mode's instructions")
    parser.add_argument("--journal", action="store_true", help="Use public notes plus one action")
    parser.add_argument("--no-odometry", action="store_true", help="Hide pose and measured motion")
    parser.add_argument(
        "--reobserve-m", type=float, help="Stop for fresh RGB after this path length"
    )
    parser.add_argument(
        "--reobserve-deg", type=float, help="Stop after this much cumulative rotation"
    )
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--output", type=Path, default=Path("runs"))
    args = parser.parse_args()
    if args.max_turns <= 0 or not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error("Budgets must be positive and finite")
    intervals = (args.reobserve_m, args.reobserve_deg)
    if any(v is not None and (not math.isfinite(v) or v <= 0) for v in intervals):
        parser.error("Observation intervals must be positive and finite")
    if args.demo and (args.task is not None or args.task_file or args.journal or any(intervals)):
        parser.error("--demo requires the default task, action format and observation intervals")
    if args.task is not None and not args.task.strip():
        parser.error("Provide a non-empty task")
    if args.demo:
        model = Demo(ROOT / "sim/mujoco/demo.json")
    else:
        if not args.model or not args.base_url:
            parser.error("Set EAGLEHOUND_MODEL and EAGLEHOUND_BASE_URL or pass --demo")
        model = ResponsesModel(args.base_url, args.model, os.getenv("EAGLEHOUND_API_KEY", ""))

    annotation = None
    task = args.task
    if task is None:
        annotation = Task.model_validate_json(
            (args.task_file or ROOT / "tasks/table.json").read_bytes()
        )
        task = annotation.task
    default_prompt = ROOT / "prompts" / ("journal.md" if args.journal else "search.md")
    prompt = (args.prompt or default_prompt).read_text(encoding="utf8")
    try:
        from sim.mujoco import Inspector, Room
    except ModuleNotFoundError as exc:
        if exc.name in {"mujoco", "numpy", "PIL"}:
            parser.error("Run uv sync --frozen --extra mujoco first")
        raise

    with closing(
        Room(
            odometry=not args.no_odometry,
            reobserve_m=args.reobserve_m,
            reobserve_deg=args.reobserve_deg,
        )
    ) as env:
        experiment = Experiment(args.output, Inspector(env), annotation)
        print(f"Run: {experiment.path.resolve()}", flush=True)
        result = run(
            env,
            model,
            experiment,
            task=task,
            prompt=prompt,
            max_turns=args.max_turns,
            seconds=args.seconds,
            journal=args.journal,
            metadata={
                "backend": "mujoco",
                "version": version("mujoco"),
                "git": revision(),
                "scene": env.config,
                "scene_sha256": hashlib.sha256(env.scene.read_bytes()).hexdigest(),
                "mode": "scripted" if args.demo else "responses",
            },
        )
    print(json.dumps(result, ensure_ascii=False))
    print(f"Report: {(experiment.path / 'index.html').resolve()}")
    if result["termination"] == "model_error":
        print(experiment.events[-1]["error"])
    return 0 if result["termination"] == "found" and result["success"] is not False else 1


if __name__ == "__main__":
    raise SystemExit(main())
