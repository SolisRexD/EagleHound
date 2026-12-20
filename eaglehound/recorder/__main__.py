import argparse
import json
from pathlib import Path

from .replay import replay_episode
from .validation import validate_episode


def main():
    parser = argparse.ArgumentParser(description="Inspect a FlowEpisode v1 directory")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="validate schema, media and timestamps")
    validate.add_argument("episode", type=Path)
    replay = commands.add_parser("replay", help="check timing and optionally annotate samples")
    replay.add_argument("episode", type=Path)
    replay.add_argument("--camera", default="main")
    replay.add_argument("--out", type=Path, help="write JPEGs to a new directory")
    replay.add_argument("--every", type=int, default=24)
    replay.add_argument("--limit", type=int, default=12)
    replay.add_argument("--require-aligned", action="store_true", help="fail if drift >= one frame")
    args = parser.parse_args()
    try:
        if args.command == "validate":
            result = validate_episode(args.episode)
        else:
            result = replay_episode(
                args.episode,
                camera_id=args.camera,
                output=args.out,
                every=args.every,
                limit=args.limit,
            )
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if (
        args.command == "replay"
        and args.require_aligned
        and not result["replay"]["within_one_frame"]
    ):
        parser.exit(1, "timeline exceeds one frame or has insufficient frames\n")


if __name__ == "__main__":
    main()
