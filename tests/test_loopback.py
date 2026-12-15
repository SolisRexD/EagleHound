"""Exercise the real CLI and HTTP adapter against a local, scripted endpoint."""

import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from eaglehound.__main__ import main


@pytest.mark.simulation
@pytest.mark.parametrize("variant", ["baseline", "visual", "journal"])
def test_local_http_round_trip(monkeypatch, tmp_path, variant):
    pytest.importorskip("mujoco")
    requests = []
    flags = [] if variant == "baseline" else ["--no-odometry", "--reobserve-deg", "60"]
    if variant == "journal":
        flags.append("--journal")
    actions = [
        {"action": "trajectory", "waypoints": [{"x": 0, "y": 0, "z": 0, "yaw": 1.5}]},
        {"action": "finish", "result": "failed", "reason": "scripted response"},
    ]

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text = json.dumps(actions[len(requests)])
            if variant == "journal":
                text = "面前有蓝色箱子，查看左边。\n" + text
            reply = json.dumps(
                {
                    "model": "served",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ],
                }
            ).encode()
            requests.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    monkeypatch.setenv("EAGLEHOUND_API_KEY", "dummy-test-key")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "eaglehound",
                    *flags,
                    "--base-url",
                    f"http://127.0.0.1:{server.server_port}/v1",
                    "--model",
                    "requested",
                    "--task",
                    "查看房间",
                    "--max-turns",
                    "2",
                    "--output",
                    str(tmp_path),
                ],
            )
            assert main() == 1
        finally:
            server.shutdown()
            worker.join()

    assert len(requests) == 2
    path = next(tmp_path.iterdir())
    for frame, (route, payload) in enumerate(requests, 1):
        assert route == "/v1/responses"
        content = payload["input"][0]["content"]
        text = content[0]["text"]
        if variant == "journal":
            assert "查看房间" in text and f"当前 #{frame} 位姿未知" in text
            assert ("面前有蓝色箱子" in text) == (frame == 2)
            assert ("请求：(0, 0, 0) m / +85.9°" in text) == (frame == 2)
        else:
            ctx = json.loads(text)
            assert ctx["task"] == "查看房间" and ctx["frame_id"] == frame
            if variant == "visual":
                assert ctx["state"]["odometry"] is None
        if variant != "baseline":
            assert '"provides_odometry": false' in text
            assert "1.047" not in text
        image = base64.b64decode(content[1]["image_url"].split(",")[1])
        assert image == (path / f"{frame}.png").read_bytes()
    if variant == "baseline":
        assert ctx["history"][0]["feedback"]["status"] == "completed"
    else:
        assert '"actual": null' in text and "reobserve" in text
        track = json.loads((path / "private/trajectory.json").read_bytes())
        assert len(track) == 2 and track[-1]["yaw"] == pytest.approx(1.04719755)
    assert (path / "1.png").read_bytes() != (path / "2.png").read_bytes()
    result = json.loads((path / "result.json").read_bytes())
    assert result["termination"] == "failed" and result["success"] is None
    assert not any(b"dummy-test-key" in f.read_bytes() for f in path.rglob("*") if f.is_file())
