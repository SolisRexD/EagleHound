"""Composition root. Run from a checkout with python -m eaglehound."""

import argparse
import asyncio
import hashlib
import json
import math
import os
import subprocess
from contextlib import AsyncExitStack, closing
from importlib.metadata import version
from pathlib import Path

import httpx

from .experiment import Experiment, Task
from .harness import run
from .live import LiveSettings, run_live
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

    async def decide(self, instructions, context, images, timeout):
        return self.complete(instructions, context, images[-1], timeout)


def revision():
    try:

        def git(*args):
            return subprocess.check_output(
                ["git", *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
            ).strip()

        dirty = git("status", "--porcelain", "--", "eaglehound", "prompts", "sim", "tasks")
        return git("rev-parse", "HEAD") + ("+dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return None


async def live_session(args, env, experiment, model, settings, view, options):
    watch_model = None
    watch_prompt = (
        (ROOT / "prompts/watch.md").read_text(encoding="utf8") if args.watch_after else ""
    )
    async with AsyncExitStack() as stack:
        if args.basalt_url:
            from .basalt_navigation import BasaltNavigation

            options["metadata"]["mode"] = "basalt"
            model = BasaltNavigation(
                args.basalt_url,
                os.getenv("EAGLEHOUND_BASALT_API_KEY", ""),
                prompt=options["prompt"],
                watch_prompt=watch_prompt,
            )
            stack.push_async_callback(model.aclose)
        elif model is None:
            client = await stack.enter_async_context(httpx.AsyncClient())
            key = os.getenv("EAGLEHOUND_API_KEY", "")
            model = ResponsesModel(args.base_url, args.model, key, client=client)
            if args.watch_model:
                watch_model = ResponsesModel(
                    args.watch_base_url or args.base_url,
                    args.watch_model,
                    os.getenv("EAGLEHOUND_WATCH_API_KEY", "") if args.watch_base_url else key,
                    client=client,
                )
        return await run_live(
            env,
            model,
            experiment,
            **options,
            settings=settings,
            view=view,
            watch_prompt=watch_prompt,
            watch_model=watch_model,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="EagleHound · embodied search")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--demo", action="store_true", help="Run an offline scripted smoke test")
    sources.add_argument("--manual", action="store_true", help="Keyboard control in first person")
    sources.add_argument("--desktop", action="store_true", help="Open the Agent Workbench GUI")
    sources.add_argument(
        "--basalt-url", help="Live navigation via one Basalt WebSocket (default 2 latest images)"
    )
    parser.add_argument("--live", action="store_true", help="Run a continuous camera clock")
    parser.add_argument("--view", action="store_true", help="Show first-person RGB in a window")
    parser.add_argument("--fps", type=int, help="Camera ticks per simulated second (default 24)")
    parser.add_argument("--speed", type=float, help="Simulation time multiplier (default 1)")
    parser.add_argument(
        "--images", type=int, help="Max images per decision (1-16, default 7; Basalt 1-2, default 2)"
    )
    parser.add_argument(
        "--max-age", type=float, help="Discard older decisions (seconds, default 30)"
    )
    parser.add_argument(
        "--watch-after", type=float, help="Min simulated seconds between in-motion visual checks"
    )
    parser.add_argument("--watch-model", help="Optional separate model for in-motion checks")
    parser.add_argument("--watch-base-url", help="Separate endpoint; uses EAGLEHOUND_WATCH_API_KEY")
    parser.add_argument("--model", default=os.getenv("EAGLEHOUND_MODEL"))
    parser.add_argument("--base-url", default=os.getenv("EAGLEHOUND_BASE_URL"))
    parser.add_argument("--stream", action="store_true", help="Use an SSE streaming inference endpoint")
    parser.add_argument(
        "--stream-endpoint",
        default="/responses",
        help="Endpoint path for --stream (default /responses)",
    )
    tasks = parser.add_mutually_exclusive_group()
    tasks.add_argument("--task", help="Free-text, unscored task")
    tasks.add_argument("--task-file", type=Path, help="Annotated task JSON for the selected scene")
    parser.add_argument("--prompt", type=Path, help="Override the selected mode's instructions")
    parser.add_argument("--journal", action="store_true", help="Use public notes plus one action")
    parser.add_argument(
        "--spatial",
        action="store_true",
        help="Add view recall and motion descriptions (implies --journal)",
    )
    parser.add_argument("--no-odometry", action="store_true", help="Hide pose and measured motion")
    parser.add_argument(
        "--reobserve-m", type=float, help="Stop for fresh RGB after this path length"
    )
    parser.add_argument(
        "--reobserve-deg", type=float, help="Stop after this much cumulative rotation"
    )
    parser.add_argument("--max-turns", type=int)
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--output", type=Path, default=Path("runs"))
    args = parser.parse_args()
    if args.desktop:
        from .agent_app.gui import run_gui

        return run_gui(
            args.base_url,
            args.model,
            os.getenv("EAGLEHOUND_API_KEY", ""),
            stream=args.stream,
            endpoint=args.stream_endpoint,
        )
    args.journal = args.journal or args.spatial
    if args.basalt_url is not None:
        from .basalt_navigation import validate_url

        try:
            validate_url(args.basalt_url)
        except ValueError as exc:
            parser.error(str(exc))
        if args.journal or args.watch_model or args.watch_base_url or args.stream:
            parser.error(
                "--basalt-url uses one JSON session without --journal, --spatial, "
                "--watch-model, --watch-base-url or --stream"
            )
        args.live = True
        if args.images is None:
            args.images = 2
        if args.images not in (1, 2):
            parser.error("--basalt-url requires --images 1 or 2")
    if args.manual:
        args.live = args.view = True
    if args.max_turns is None:
        args.max_turns = 1000 if args.manual else 12
    params = {
        "fps": args.fps,
        "speed": args.speed,
        "images": args.images,
        "max_age_s": args.max_age,
        "watch_after_s": args.watch_after,
    }
    if not args.live and (args.view or any(v is not None for v in params.values())):
        parser.error("Camera options require --live or --manual")
    if args.manual and args.journal:
        parser.error("--manual uses keyboard commands without a model journal")
    if (args.demo or args.manual) and args.watch_after is not None:
        parser.error("--watch-after requires a model")
    if args.watch_model and args.watch_after is None:
        parser.error("--watch-model requires --watch-after")
    if args.watch_base_url is not None and (not args.watch_base_url or not args.watch_model):
        parser.error("--watch-base-url requires a nonempty URL and --watch-model")
    try:
        settings = LiveSettings(
            incremental=bool(args.basalt_url), **{k: v for k, v in params.items() if v is not None}
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.max_turns <= 0 or not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error("Budgets must be positive and finite")
    intervals = (args.reobserve_m, args.reobserve_deg)
    if any(v is not None and (not math.isfinite(v) or v <= 0) for v in intervals):
        parser.error("Observation intervals must be positive and finite")
    if args.demo and (args.task is not None or args.task_file or args.journal or any(intervals)):
        parser.error("--demo requires the default task, action format and observation intervals")
    if args.task is not None and not args.task.strip():
        parser.error("Provide a non-empty task")
    model = None
    if args.demo:
        model = Demo(ROOT / "sim/mujoco/demo.json")
    elif not args.manual and not args.basalt_url:
        if not args.model or not args.base_url:
            parser.error("Set EAGLEHOUND_MODEL and EAGLEHOUND_BASE_URL or pass --demo")
        if not args.live:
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
    if args.spatial:
        prompt += "\n" + (ROOT / "prompts/spatial.md").read_text(encoding="utf8")
    if args.live:
        prompt += "\n" + (ROOT / "prompts/live.md").read_text(encoding="utf8")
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
        view = None
        if args.view:
            from .view import Keyboard, View

            view = View(task, args.manual)
            if args.manual:
                model = Keyboard(view)
        options = {
            "task": task,
            "prompt": prompt,
            "max_turns": args.max_turns,
            "seconds": args.seconds,
            "journal": args.journal,
            "spatial": args.spatial,
            "metadata": {
                "backend": "mujoco",
                "version": version("mujoco"),
                "git": revision(),
                "scene": env.config,
                "scene_sha256": hashlib.sha256(env.scene.read_bytes()).hexdigest(),
                "mode": "scripted" if args.demo else "manual" if args.manual else "responses",
            },
        }
        if args.live:
            result = asyncio.run(
                live_session(args, env, experiment, model, settings, view, options)
            )
        else:
            result = run(env, model, experiment, **options)
    print(json.dumps(result, ensure_ascii=False))
    print(f"Report: {(experiment.path / 'index.html').resolve()}")
    if result["termination"] == "model_error":
        print(experiment.events[-1]["error"])
    return 0 if result["termination"] == "found" and result["success"] is not False else 1


if __name__ == "__main__":
    raise SystemExit(main())
