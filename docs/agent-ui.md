# Agent UI and runtime

## Scope

`eaglehound.agent_app` is the new Agent layer and the migration target for the existing
robot protocol and live loop. `HTTPInferenceSession` connects it to ordinary
Responses/Chat Completions requests or an SSE endpoint through the same Agent and Body
contracts.

The three boundaries are:

- `InferenceSession`: persistent stream of text, tool calls, turn completion and errors.
- `Body`: observations plus a small set of tools and cancellation of the current action.
- `Agent`: routes observations and user messages, executes tool calls, returns tool results,
  and drops stale output after an interruption or cancellation.

`StandardAPIAdapter` converts an ordinary in-process request/response client into the same
session interface. `HTTPInferenceSession` provides the networked version and supports
`request_on_observation=True` for simple observation-triggered requests.

`WebSocketInferenceSession` connects directly to vLLM-Omni's OpenAI Realtime WebSocket. It keeps one session open and appends camera frames through `input_audio_buffer.append.video_frames`, so observations remain a continuous stream instead of separate image turns. User messages use the same append/commit path. MiniCPM-o's native duplex capability reports no server-side tools; the client therefore accepts an explicit streamed `ACTION {"name":"...","arguments":{...}}` line as the application-level bridge into Body tools.

Install the optional transport with `uv sync --extra realtime`, then pass the `ws://` or `wss://` endpoint to the same `Agent` class. For the current MiniCPM-o deployment, use `?duplex=1&autostart=0&model=minicpm-o-4_5`; `autostart=0` is required when the client sends session instructions. The native path supports continuous video append and model-native turn policy, but it may emit `response.listen` instead of speaking for a pure visual unit.


## Offline demo

The demo uses `FakeInferenceSession` and `FakeBody`, so it needs no API key, model, game,
or vLLM server:

```powershell
python -m eaglehound.agent_app
```

The Tkinter window has three columns:

1. chat and user interruptions;
2. Agent text, tool events, cancellation and stale-output notices;
3. the latest Body observation.

Type a message such as `向右移动` or `向左移动` to exercise a tool call. Use
`取消当前动作` while it is running to test cancellation.

To use a real endpoint, set `EAGLEHOUND_BASE_URL`, `EAGLEHOUND_MODEL`, and optionally
`EAGLEHOUND_API_KEY`, then run `python -m eaglehound --desktop`. Add `--stream` for
SSE output.

## Tests

```powershell
pytest tests/test_agent_app.py
```

The tests use the fake session/body and a fake ordinary API client. They do not create a
Tkinter window and do not connect to a real inference service.
## Current implementation status

The current implementation keeps the new design deliberately small:

```text
InferenceSession (stream or ordinary API adapter)
                  ↓ events
Agent (interrupts, stale turn filtering, tool routing)
                  ↓ tools / observations
Body (game, robot, drone, dog, or fake body)
```

The desktop demo is `eaglehound.agent_app.gui`. With no endpoint configured it uses the
offline fake session; with `EAGLEHOUND_BASE_URL` and `EAGLEHOUND_MODEL` it uses
`HTTPInferenceSession` directly. `StandardAPIAdapter` remains the formal in-process
request/response backend, not a compatibility-only shim.

The existing MuJoCo `--live` harness is migration material, not a second long-term
interactive loop. New work enters through `Agent` + `InferenceSession` + `Body`; its
experiment recorder and scorer can remain independent while the legacy decision dispatch
is moved into the new Agent path.
