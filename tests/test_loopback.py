"""Exercise the real CLI and HTTP adapter against a local, scripted endpoint."""

import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from eaglehound.__main__ import main


@pytest.mark.simulation
def test_local_http_round_trip(monkeypatch, tmp_path):
    pytest.importorskip("mujoco")
    requests = []
    actions = [
        {"action": "trajectory", "waypoints": [{"x": 0, "y": 0, "z": 0, "yaw": 1.5}]},
        {"action": "finish", "result": "failed", "reason": "scripted response"},
    ]

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = json.dumps(
                {
                    "model": "served",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": json.dumps(actions[len(requests)])}
                            ],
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
        ctx = json.loads(content[0]["text"])
        assert ctx["task"] == "查看房间" and ctx["frame_id"] == frame
        image = base64.b64decode(content[1]["image_url"].split(",")[1])
        assert image == (path / f"{frame}.png").read_bytes()
    assert ctx["history"][0]["feedback"]["status"] == "completed"
    assert (path / "1.png").read_bytes() != (path / "2.png").read_bytes()
    result = json.loads((path / "result.json").read_bytes())
    assert result["termination"] == "failed" and result["success"] is None
    assert not any(b"dummy-test-key" in f.read_bytes() for f in path.rglob("*") if f.is_file())
