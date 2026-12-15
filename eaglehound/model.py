"""Text and ordered RGB samples in, public assistant response out."""

import re
from base64 import b64encode
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    usage: dict | None = None
    filtered_prefix: bool = False


class Model(Protocol):
    name: str

    def complete(self, instructions: str, context: str, png: bytes, timeout: float) -> Reply: ...


class ClipModel(Protocol):
    name: str

    async def decide(
        self, instructions: str, context: str, images: tuple[bytes, ...], timeout: float
    ) -> Reply: ...


class ModelError(Exception):
    """Safe to log. Do not include authorization headers or arbitrary remote errors."""

    def __init__(self, message: str, kind: str = "request"):
        super().__init__(message)
        self.kind = kind


class ResponsesModel:
    def __init__(
        self,
        base_url: str,
        name: str,
        api_key: str = "",
        *,
        client: httpx.AsyncClient | None = None,
    ):
        url = urlsplit(base_url)
        if not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("Provide a base URL without credentials, query or fragment")
        if url.scheme != "https" and not (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("Use HTTPS for remote inference")
        self.endpoint = base_url.rstrip("/") + "/responses"
        self.name = name
        self._client = client
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def _payload(self, instructions, context, images):
        content = [{"type": "input_text", "text": context}]
        for i, png in enumerate(images, 1):
            if len(images) > 1:
                label = f"图 {i}" + ("（当前）" if i == len(images) else "（过去）")
                content.append({"type": "input_text", "text": label})
            image = "data:image/png;base64," + b64encode(png).decode("ascii")
            content.append({"type": "input_image", "image_url": image})
        return {
            "model": self.name,
            "instructions": instructions,
            "input": [{"role": "user", "content": content}],
            "store": False,
        }

    async def decide(self, instructions, context, images, timeout):
        payload = self._payload(instructions, context, images)
        try:
            if self._client is None:
                raise ValueError("Live inference requires an open async HTTP client")
            response = await self._client.post(
                self.endpoint, headers=self._headers, json=payload, timeout=timeout
            )
        except httpx.RequestError as exc:
            raise self._transport_error(exc) from None
        return self._decode(response)

    def complete(self, instructions: str, context: str, png: bytes, timeout: float) -> Reply:
        payload = self._payload(instructions, context, (png,))
        try:
            response = httpx.post(
                self.endpoint, headers=self._headers, json=payload, timeout=timeout
            )
        except httpx.RequestError as exc:
            raise self._transport_error(exc) from None
        return self._decode(response)

    @staticmethod
    def _transport_error(exc):
        kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "request"
        return ModelError(type(exc).__name__, kind)

    @staticmethod
    def _decode(response):
        try:
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or body.get("status", "completed") != "completed":
                raise ModelError("Incomplete model response")
            parts = [
                part
                for item in body["output"]
                if item["type"] == "message" and item.get("role") == "assistant"
                for part in item["content"]
            ]
            if any(part["type"] == "refusal" for part in parts):
                raise ModelError("Model declined the request", "refusal")
            text = "".join(part["text"] for part in parts if part["type"] == "output_text")
            # Some gateways mix a leading private block into the public message.
            text, filtered = re.subn(r"(?is)^\s*<(think|thinking)>.*?</\1>\s*", "", text)
            if re.search(r"(?i)</?think(?:ing)?\b", text):
                raise ModelError("Ambiguous assistant text boundary", "invalid_output")
            if not text.strip():
                raise ModelError("Model returned no assistant text", "empty_output")
            return Reply(text, body.get("model", "unknown"), body.get("usage"), bool(filtered))
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"HTTP {exc.response.status_code}") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ModelError("Malformed Responses API payload") from None
