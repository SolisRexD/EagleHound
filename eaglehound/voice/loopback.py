from __future__ import annotations

import json
import socket
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class LoopbackResult:
    text: str
    elapsed_ms: float


class LoopbackCommandSender:
    """Send a voice command to the native client over localhost TCP."""

    def __init__(self, host: str = "127.0.0.1", port: int = 18101, timeout: float = 1.0) -> None:
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("voice command transport must stay on loopback")
        if not 1024 <= port <= 65535:
            raise ValueError("port must be in 1024..65535")
        self.host = host
        self.port = port
        self.timeout = timeout

    def send(self, text: str, *, source: str = "voice") -> LoopbackResult:
        text = " ".join(text.split())
        if not text:
            raise ValueError("empty voice command")
        payload = json.dumps({"type": "voice", "source": source, "text": text}, ensure_ascii=False)
        started = time.perf_counter()
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as connection:
            connection.sendall((payload + "\n").encode("utf-8"))
            connection.shutdown(socket.SHUT_WR)
        return LoopbackResult(text=text, elapsed_ms=(time.perf_counter() - started) * 1000.0)
