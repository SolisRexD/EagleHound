import json

import httpx
import pytest
from pydantic import ValidationError

from eaglehound.core import parse_decision
from eaglehound.experiment import Measurement, Task, score
from eaglehound.model import ModelError, ResponsesModel

MOVE = '{"action":"trajectory","waypoints":[{"x":1,"y":0,"z":0,"yaw":0}]}'


@pytest.mark.parametrize(
    "payload",
    [
        MOVE.replace('"x":1', '"x":NaN'),
        MOVE.replace('"z":0', '"z":"0"'),
        MOVE.replace('"yaw":0', '"yaw":false'),
        '{"action":"trajectory","waypoints":[]}',
        '{"action":"finish","reason":"ok","result":"maybe"}',
        '{"action":"finish","reason":"ok","result":"found","waypoints":[]}',
        '{"action":"set_motor","speed":1}',
    ],
)
def test_invalid_decisions(payload):
    with pytest.raises(ValidationError):
        parse_decision(payload)


@pytest.mark.parametrize(
    ("claim", "distance", "visible", "ok"),
    [
        ("found", 0.5, 0, False),
        ("found", 1.5, 0.9, False),
        ("failed", 0.5, 0.9, False),
        ("found", 1.0, 0.1, True),
    ],
)
def test_grade_independently(claim, distance, visible, ok):
    task = Task(task="find", target="private", max_distance_m=1, min_visible_fraction=0.1)
    measurement = Measurement(distance, visible)
    assert score(task, claim, measurement) is ok
    assert score(None, claim, measurement) is None


def test_image_and_public_text_only(monkeypatch):
    def respond(url, *, headers, json, timeout):
        assert url == "https://example.org/v1/responses"
        assert headers["Authorization"] == "Bearer dummy" and timeout == 5
        assert json["input"][0]["content"] == [
            {"type": "input_text", "text": "ctx"},
            {"type": "input_image", "image_url": "data:image/png;base64,YWJj"},
        ]
        assert json["instructions"] == "prompt" and json["model"] == "requested"
        assert json["store"] is False
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "model": "served",
                "output": [
                    {"type": "reasoning"},
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": MOVE}],
                    },
                ],
            },
        )

    monkeypatch.setattr(httpx, "post", respond)
    reply = ResponsesModel("https://example.org/v1/", "requested", "dummy").complete(
        "prompt", "ctx", b"abc", 5
    )
    assert reply.model == "served" and json.loads(reply.text) == json.loads(MOVE)


@pytest.mark.parametrize("status", [200, 401])
def test_gateway_errors_do_not_log_body(monkeypatch, status):
    def respond(url, **kwargs):
        return httpx.Response(
            status, request=httpx.Request("POST", url), text="private service detail"
        )

    monkeypatch.setattr(httpx, "post", respond)
    with pytest.raises(ModelError) as error:
        ResponsesModel("https://example.org", "model", "secret").complete("", "", b"", 3)
    assert "secret" not in str(error.value) and "private" not in str(error.value)


@pytest.mark.parametrize(
    "part,kind",
    [
        ({"type": "output_text", "text": " "}, "empty_output"),
        ({"type": "refusal", "refusal": "private"}, "refusal"),
        ({"type": "output_text", "text": "<think>private"}, "invalid_output"),
        ({"type": "output_text", "text": "<think>private</think>\n" + MOVE}, None),
    ],
)
def test_only_public_assistant_output(monkeypatch, part, kind):
    def respond(url, **kwargs):
        message = {"type": "message", "role": "assistant", "content": [part]}
        return httpx.Response(200, request=httpx.Request("POST", url), json={"output": [message]})

    monkeypatch.setattr(httpx, "post", respond)
    model = ResponsesModel("https://example.org", "test")
    if kind:
        with pytest.raises(ModelError) as error:
            model.complete("", "", b"", 5)
        assert error.value.kind == kind and "private" not in str(error.value)
    else:
        reply = model.complete("", "", b"", 5)
        assert reply.filtered_prefix and reply.text == MOVE


def test_read_timeout_is_not_empty_text(monkeypatch):
    def respond(url, **kwargs):
        raise httpx.ReadTimeout("private")

    monkeypatch.setattr(httpx, "post", respond)
    with pytest.raises(ModelError) as error:
        ResponsesModel("https://example.org", "test").complete("", "", b"", 5)
    assert error.value.kind == "timeout" and str(error.value) == "ReadTimeout"
