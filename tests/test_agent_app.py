import asyncio
import json

import httpx

from eaglehound.agent_app.adapters import APIResponse, FakeInferenceSession, StandardAPIAdapter
from eaglehound.agent_app.body import FakeBody
from eaglehound.agent_app.http import HTTPInferenceSession
from eaglehound.agent_app.inference import ToolCallRequest
from eaglehound.agent_app.runtime import Agent, AgentEvent


def test_fake_agent_routes_user_and_tool_result():
    events: list[AgentEvent] = []
    body = FakeBody(action_delay=0.01)
    session = FakeInferenceSession()
    agent = Agent(session, body, events.append)

    async def run():
        await agent.start("demo")
        await agent.send_user_message("向右移动")
        await asyncio.sleep(0.3)
        await agent.close()

    asyncio.run(run())
    assert body.position == 1
    assert any(event.kind == "tool_finished" for event in events)
    assert any("moved right" in event.message for event in events)


def test_user_interrupt_cancels_in_flight_tool():
    events: list[AgentEvent] = []
    body = FakeBody(action_delay=0.5)
    session = FakeInferenceSession()
    agent = Agent(session, body, events.append)

    async def run():
        await agent.start("demo")
        await agent.send_user_message("向右移动")
        await asyncio.sleep(0.03)
        await agent.cancel_current_action()
        await asyncio.sleep(0.03)
        await agent.close()

    asyncio.run(run())
    assert body.position == 0
    assert any(event.kind == "cancelled" for event in events)


def test_new_user_message_cancels_current_tool_before_replanning():
    events: list[AgentEvent] = []
    body = FakeBody(action_delay=0.5)
    session = FakeInferenceSession()
    agent = Agent(session, body, events.append)

    async def run():
        await agent.start("demo")
        await agent.send_user_message("向右移动")
        await asyncio.sleep(0.03)
        await agent.send_user_message("向左移动")
        await asyncio.sleep(0.03)
        await agent.close()

    asyncio.run(run())
    assert body.position == 0
    assert any(event.kind == "user" and event.message == "向左移动" for event in events)


def test_standard_api_adapter_normalizes_tool_calls():
    async def client(request):
        return APIResponse(
            text="ready",
            tool_calls=(
                ToolCallRequest("call-1", "stop", {}, 1),
            ),
        )

    adapter = StandardAPIAdapter(client)
    received = []

    async def run():
        await adapter.start("demo", FakeBody().tools())
        await adapter.push_user_message("stop")
        for _ in range(3):
            received.append(await anext(adapter.events()))
        await adapter.close()

    asyncio.run(run())
    assert received[0].text == "ready"
    assert received[1].name == "stop"
    assert received[2].reason == "completed"


def test_http_session_normalizes_standard_and_sse_responses():
    async def handler(request):
        if request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b"event: response.output_text.delta\n"
                    b"data: {\"delta\":\"hi\"}\n\n"
                    b"event: response.completed\n"
                    b"data: {}\n\n"
                ),
            )
        return httpx.Response(200, json={"output_text": "hello"})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ordinary = HTTPInferenceSession("http://127.0.0.1:8000/v1", "demo", client=client)
        await ordinary.start("demo", ())
        await ordinary.push_user_message("hello")
        ordinary_events = [await anext(ordinary.events()), await anext(ordinary.events())]
        assert ordinary_events[0].text == "hello"

        streaming = HTTPInferenceSession(
            "http://127.0.0.1:8000/v1", "demo", stream=True, endpoint="/stream", client=client
        )
        await streaming.start("demo", ())
        await streaming.push_user_message("hello")
        stream_events = [await anext(streaming.events()), await anext(streaming.events())]
        assert stream_events[0].text == "hi"
        await ordinary.close()
        await streaming.close()
        await client.aclose()

    asyncio.run(run())


def test_http_session_uses_chat_completions_content_types():
    captured = {}

    async def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "观察完成"}}],
            },
        )

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        session = HTTPInferenceSession(
            "http://127.0.0.1:8000/v1",
            "demo",
            endpoint="/chat/completions",
            client=client,
        )
        await session.start("observe", ())
        await session.push_user_message("看画面")
        events = [await anext(session.events()), await anext(session.events())]
        await session.close()
        await client.aclose()
        return events

    events = asyncio.run(run())
    assert captured["messages"][0]["role"] == "system"
    content = captured["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "Task: observe\nUser: 看画面"}
    assert events[0].text == "观察完成"


def test_http_session_reads_eventless_chat_completion_chunks():
    async def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":"hi"}}]}\n\n'
                b'data: [DONE]\n\n'
            ),
        )

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        session = HTTPInferenceSession(
            "http://127.0.0.1:8000/v1",
            "demo",
            stream=True,
            endpoint="/chat/completions",
            client=client,
        )
        await session.start("observe", ())
        await session.push_user_message("看画面")
        events = [await anext(session.events()), await anext(session.events())]
        await session.close()
        await client.aclose()
        return events

    events = asyncio.run(run())
    assert events[0].text == "hi"
    assert events[1].reason == "completed"
