"""Offline checks of the declared scene contracts, without loading a controller or model."""

import json
import re
import tomllib
from pathlib import Path

import pytest

PROFILES = Path(__file__).resolve().parents[1] / "profiles"
BILI = "bilibili_watch"
MC = "minecraft_nav"
CS = "cs_range"
GO = "go_board"


def load_scene(name):
    root = PROFILES / name
    profile = tomllib.loads((root / "profile.toml").read_text(encoding="utf-8"))
    grammar = json.loads((root / profile["schema_file"]).read_text(encoding="utf-8"))
    manual = (root / profile["manual_file"]).read_text(encoding="utf-8")
    return profile, grammar, manual


def accepts(schema, value):
    """Match the small JSON Schema subset in the profiles, not Basalt's token mask."""

    def matches(rule, item):
        if "$ref" in rule:
            return matches(schema["$defs"][rule["$ref"].removeprefix("#/$defs/")], item)
        if "oneOf" in rule:
            return sum(matches(branch, item) for branch in rule["oneOf"]) == 1
        if "const" in rule:
            return item == rule["const"]
        if "enum" in rule:
            return any(type(item) is type(option) and item == option for option in rule["enum"])
        match rule["type"]:
            case "object":
                props = rule["properties"]
                assert rule["additionalProperties"] is False
                return (
                    isinstance(item, dict)
                    and set(rule["required"]) <= item.keys() <= props.keys()
                    and all(matches(props[key], val) for key, val in item.items())
                )
            case "array":
                return (
                    isinstance(item, list)
                    and rule.get("minItems", 0) <= len(item) <= rule["maxItems"]
                    and all(matches(rule["items"], entry) for entry in item)
                )
            case "string":
                return isinstance(item, str) and rule["minLength"] <= len(item) <= rule["maxLength"]
            case "number":
                return type(item) in (int, float) and rule["minimum"] <= item <= rule["maximum"]
            case _:
                pytest.fail(f"Unchecked scene rule: {rule}")

    return matches(schema, value)


@pytest.mark.parametrize("name", [BILI, MC, CS, GO])
def test_manual_examples_include_idle_and_match_scene(name):
    profile, grammar, manual = load_scene(name)
    assert profile["name"] == name
    assert profile["mode"] == "control" and profile["focus_guard"].strip()
    assert grammar["kind"] == "json_schema"
    assert profile["inference"]["effort"] == "off" and grammar["think"] is False
    blocks = re.findall(r"```jsonl?\s*(.*?)```", manual, re.DOTALL)
    examples = [json.loads(line) for block in blocks for line in block.splitlines() if line.strip()]
    assert examples
    for reply in examples:
        assert accepts(grammar["schema"], reply), reply
        assert reply.get("view", "normal") in {"fast", "normal", "detail", "detail_once"}
    idle = examples[0]
    assert "mouse" not in idle and idle.get("mb", "N") == "N"
    assert not any(idle.get(key) for key in ("tap", "hold", "click", "rx", "ry", "yaw", "pitch"))
    assert any("mouse" in reply or reply.get("tap") or reply.get("hold") for reply in examples)


def test_watch_playback_is_one_shortcut_or_one_pointer_action():
    _, grammar, _ = load_scene(BILI)
    status = {"summary": "观影", "view": "normal"}
    point = {"x": 0.25, "y": 0.8}
    drag = {**point, "drag_x": 0.6, "drag_y": 0.8, "drag_button": "left"}
    for tap in ([], ["space"], ["right"], ["d"]):
        assert accepts(grammar["schema"], dict(status, tap=tap))
    for tap in (["q"], ["ctrl+w"], ["space", "space"]):
        assert not accepts(grammar["schema"], dict(status, tap=tap))
    assert accepts(grammar["schema"], dict(status, mouse=drag))
    assert not accepts(grammar["schema"], dict(status, tap=["space"], mouse=drag))
    for mouse in (
        point,
        dict(point, click=""),
        dict(point, click="right"),
        dict(point, x=300, click="left"),
        dict(point, y="0.8", click="left"),
        dict(point, drag_button="left"),
        dict(drag, click="left"),
        dict(drag, drag_x=1.01),
        dict(drag, drag_y=-0.01),
        dict(point, scroll_y=100),
    ):
        assert not accepts(grammar["schema"], dict(status, mouse=mouse)), mouse


def test_navigation_uses_the_remappable_keys_and_excludes_conflicting_inputs():
    profile, grammar, _ = load_scene(MC)
    schema = grammar["schema"]
    status = {"step": "找树", "view": "normal"}
    move = dict(status, rx=0.25, ry=-0.1)
    keymap = profile["keymap"]
    for key in ("fwd", "back", "left", "right", "jump", "sneak", "sprint"):
        assert keymap[key]
        hold = ["fwd", key] if key in {"jump", "sprint"} else [key]
        assert accepts(schema, dict(move, hold=hold)), key
    assert keymap["inv"] and accepts(schema, dict(status, tap=["inv"]))
    assert len(set(keymap.values())) == len(keymap)
    assert accepts(schema, dict(status, yaw=-1, pitch=0.25))
    assert accepts(schema, dict(status, mb="L"))
    for action in (
        dict(move, hold=["w"]),
        dict(move, hold=["fwd", "back"]),
        dict(move, hold=["left", "right"]),
        dict(move, hold=["fwd"], yaw=0.5, pitch=0),
        dict(move, hold=[], rx=0.51),
        dict(move, hold=[], ry=-0.51),
        dict(status, yaw=0, pitch=2),
        dict(status, tap=["q"]),
        dict(status, tap=["esc"]),
        dict(status, tap=["1", "2"]),
        dict(status, mb="L", click="right"),
        dict(status, mb="L", hold=["fwd"]),
    ):
        assert not accepts(schema, action), action


def test_board_waits_without_moving_and_only_clicks_normalized_points():
    _, grammar, _ = load_scene(GO)
    wait = {"summary": "等对手", "view": "detail"}
    point = {"x": 0.5, "y": 0.45, "click": "left"}
    assert accepts(grammar["schema"], wait)
    assert accepts(grammar["schema"], dict(wait, mouse=point))
    for mouse in (
        dict(point, click=""),
        dict(point, x=-0.1),
        dict(point, y=720),
        {"click": "left"},
    ):
        assert not accepts(grammar["schema"], dict(wait, mouse=mouse)), mouse


def test_local_range_has_no_continuous_fire_or_combined_commands():
    profile, grammar, manual = load_scene(CS)
    assert "-insecure" in profile["description"] and "-insecure" in manual
    assert accepts(grammar["schema"], {"mb": "N"})
    for action in (
        {"mb": "L"},
        {"click": "right"},
        {"rx": 0.1, "ry": 0, "click": "left"},
        {"rx": 100, "ry": 0},
        {"yaw": -1.1},
        {"tap": ["r"], "click": "left"},
    ):
        assert not accepts(grammar["schema"], action), action
