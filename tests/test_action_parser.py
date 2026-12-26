from eaglehound.agent_app.action_parser import RILStreamParser


def test_ril_parser_handles_compact_actions_and_bounds():
    parser = RILStreamParser()
    events = parser.feed('«click!0.25,0.5»«rclick!0.8,1»«scroll!-2»«key!ctrl+l»«wait!»')
    assert [event.name for event in events] == [
        "mouse_click",
        "mouse_click",
        "scroll",
        "press_key",
        "wait",
    ]
    assert events[0].arguments == {"x": 0.25, "y": 0.5, "button": "left"}
    assert events[1].arguments["button"] == "right"
    assert events[2].arguments == {"dy": -2}


def test_ril_parser_survives_delta_boundaries_and_streams_type():
    parser = RILStreamParser()
    assert parser.feed("prefix «type!\"") == []
    first = parser.feed("你好")
    second = parser.feed("世界\"»")
    assert [event.arguments["text"] for event in first] == ["你好"]
    assert second[-1].final is True
    assert second[-1].arguments == {"text": "", "final": True, "length": 4}


def test_ril_parser_rejects_invalid_coordinates():
    parser = RILStreamParser()
    assert parser.feed("«click!1.2,0.5»«scroll!bad»") == []
