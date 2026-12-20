"""One Basalt conversation for stationary decisions and in-motion visual checks."""

import asyncio
from io import BytesIO
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from .agent_app.basalt_flow import BasaltFlowSession
from .agent_app.body import Observation
from .agent_app.inference import SessionError, TextDelta, TurnFinished
from .core import Decision
from .live import Watch
from .model import ModelError, Reply

REQUEST_ERRORS = (OSError, EOFError, RuntimeError, ValueError, TypeError, ImportError)
try:
    from websockets.exceptions import WebSocketException
except ImportError:
    pass
else:
    REQUEST_ERRORS += (WebSocketException,)


def validate_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        local = parts.hostname in {"127.0.0.1", "localhost", "::1"}
        if (
            parts.hostname
            and parts.port != 0
            and parts.username is None
            and not parts.query
            and not parts.fragment
            and (parts.scheme == "wss" or (local and parts.scheme == "ws"))
        ):
            return
    except ValueError:
        pass
    raise ValueError("Use --basalt-url wss://host or local ws://host without credentials or query")


def _rgb_frames(images: tuple[bytes, ...]) -> list[Observation]:
    from PIL import Image

    frames = []
    for index, data in enumerate(images[-2:]):
        with Image.open(BytesIO(data)) as image:
            frames.append(
                Observation(
                    index,
                    rgb=image.convert("RGB").tobytes(),
                    width=image.width,
                    height=image.height,
                )
            )
    return frames


class BasaltNavigation:
    name = "basalt-flow"

    def __init__(self, url: str, api_key: str, *, prompt: str, watch_prompt: str = ""):
        self.watch_prompt = watch_prompt
        system = "主决策模式（只允许 trajectory 或 finish）\n" + prompt
        system += (
            "\n探索时先转向观察可通行的方向。若反馈为 blocked，依据 actual 判断实际位移，"
            "优先退回刚经过的空地或原地转向，再沿空旷方向绕行。不要在障碍前反复横移。"
        )
        if watch_prompt:
            system += "\n途中观察模式（只允许 pause 或 continue）\n" + watch_prompt
            system += "\n每轮只遵循本轮指定模式的规则。"
        self.session = BasaltFlowSession(
            url,
            api_key,
            system_prompt=system,
            grammar=TypeAdapter(Decision | Watch if watch_prompt else Decision).json_schema(),
            max_new=384,
            reconnect=False,
        )
        self._start: asyncio.Task[None] | None = None
        self._failed = False

    async def aclose(self):
        if self._start and not self._start.done():
            self._start.cancel()
            await asyncio.gather(self._start, return_exceptions=True)
        await self.session.close()

    async def decide(self, instructions, context, images, timeout) -> Reply:
        if self._failed:
            raise ModelError("Basalt session unavailable")
        try:
            async with asyncio.timeout(timeout):
                if self._start is None:
                    self._start = asyncio.create_task(self.session.start("", ()))
                await asyncio.shield(self._start)
                frames = await asyncio.to_thread(_rgb_frames, images)
                watch = self.watch_prompt and instructions == self.watch_prompt
                mode = "途中观察（pause/continue）" if watch else "主决策（trajectory/finish）"
                return await self._step(frames, f"{mode}\n{context}\n")
        except TimeoutError:
            raise ModelError("Basalt request timed out", "timeout") from None
        except ModelError:
            self._failed = True
            raise
        except REQUEST_ERRORS as exc:
            self._failed = True
            raise ModelError(f"Basalt request failed ({type(exc).__name__})") from None

    async def _step(self, frames: list[Observation], context: str) -> Reply:
        submission = asyncio.create_task(self.session.step_frames(frames, context=context))
        try:
            turn_id = await asyncio.shield(submission)
            chunks = []
            async for event in self.session.events():
                if event.turn_id is not None and event.turn_id != turn_id:
                    continue
                if isinstance(event, SessionError):
                    raise ModelError("Basalt connection or protocol failure")
                if isinstance(event, TextDelta):
                    chunks.append(event.text)
                elif isinstance(event, TurnFinished):
                    text = "".join(chunks)
                    if event.reason not in {"stop", "completed"} or not text.strip():
                        raise ModelError("Incomplete Basalt reply", "invalid_output")
                    return Reply(text, self.name)
                else:
                    raise ModelError("Unexpected Basalt tool call", "invalid_output")
            raise ModelError("Basalt connection closed")
        except asyncio.CancelledError:
            try:
                async with asyncio.timeout(2):
                    await submission
                    await self.session.cancel_turn()
                    await self.session.compact("上一轮已撤销。以接下来的观测和实际执行反馈为准。")
            except REQUEST_ERRORS:
                self._failed = True
            raise
