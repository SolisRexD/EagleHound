# Remote vLLM-Omni State — 2026-12-18

## Container

- Host: `10.13.0.9`
- Container: `lab-09-dyy`
- SSH: `ssh -p 22009 root@10.13.0.9`
- vLLM environment: `/root/vllm-omni/.venv`
- Planned service port: `8091`

## Downloaded 4-bit model

- ModelScope repository: `tclf90/Qwen3-Omni-30B-A3B-Instruct-AWQ-No-TTS`
- Local path: `/root/models/Qwen3-Omni-30B-A3B-AWQ-No-TTS`
- Format: AWQ, 4-bit, group size 128, vLLM-oriented configuration
- Scope: no Talker/TTS module; suitable for visual/text agent experiments and first service bring-up
- Verification: all 7 indexed safetensors are present; no `.incomplete` files remain

## Other available option

- ModelScope repository: `cpatonn-mirror/Qwen3-Omni-30B-A3B-Instruct-AWQ-4bit`
- Approximate size: 27.5 GiB
- Format: compressed-tensors `pack-quantized`, 4-bit
- Status: metadata checked, full download deferred

## Next action

Recheck shared GPU availability, then run a minimal vLLM-Omni startup using the No-TTS AWQ model with stage overrides and verify port `8091` before adding any higher-level integration.

## 2026-12-18 verification update

- vLLM serves `qwen3-omni-awq-no-tts` on remote GPU `1`, container port `8091`.
- Tool calling is enabled with `--enable-auto-tool-choice --tool-call-parser hermes`.
- Local SSH tunnel verified at `127.0.0.1:18091`.
- The local Hollow Knight window was captured successfully.
- Streamed visual inference succeeded through Chat Completions.
- Agent tool execution succeeded once: `press_key(right, 0.2s)`, followed by key release and normal turn completion.
- Fixed Chat Completions content type and eventless `chat.completion.chunk` parsing in `eaglehound/agent_app/http.py`.
- Focused HTTP regression tests pass.

## 2026-12-18 prompt iteration

- Added a concise embodied-agent prompt in `HTTPInferenceSession`: successive observations are one timeline, report only visible facts, prefer bounded tool calls, and use `hold_keys` for planned combinations instead of long visual essays.
- Chat Completions now detects the actual image MIME from the captured bytes; the Windows capturer currently emits BMP.
- A second end-to-end run with the new prompt completed one bounded tool action (`press_key(down)`) and stopped normally.
- Current deployed API exposes ordinary `/v1/chat/completions` and SSE output only; it does not expose a persistent video-frame stream route. Repeated single-frame requests therefore provide fresh images but are not automatically interpreted as one continuous animation. A future input-stream iteration should use the vLLM-Omni video-stream API or send a short video/multi-frame segment per request.

## 2026-12-18 Native MiniCPM-o duplex deployment

- Model downloaded from ModelScope: `/root/models/models/OpenBMB--MiniCPM-o-4_5/snapshots/master`.
- Correct runtime extras installed into `/root/vllm-omni/.venv`: `step-audio2==1.0.0`, `librosa`, `hyperpyyaml`, and supporting audio packages. Do not install `stepaudio2-minicpmo`; it conflicts with the vLLM-Omni-required `cosyvoice2` package.
- Active service: `CUDA_VISIBLE_DEVICES=5`, port `8092`, model `minicpm-o-4_5`, config `/root/eaglehound/minicpm_game.yaml`.
- Verified container-local `/v1/models` returns HTTP 200 and `/v1/realtime?duplex=1` route is active. Local tunnel used during validation: `127.0.0.1:18092 -> container:8092`.
- Working config uses one GPU, `max_sessions: 1`, eager execution, stage-0 `gpu_memory_utilization: 0.75`, `max_model_len: 8192`, stage-1/2 low budgets. Default official configs OOM during vision warmup on 32GB cards; the custom config reaches all three stage engine cores and server readiness.
- Native handshake capabilities report `supports_input_append=true`, optional input modalities `audio, video`, `supports_realtime_endpoint=true`, `tool_mode=none`, `chunk_period_ms=1000`, and `supports_image_input=false`.
- MiniCPM accepts continuous frames through `input_audio_buffer.append` with bare-base64 `video_frames`. A frame-only append must include `audio: ""`, `format: "pcm_f32le"`, and `sample_rate_hz: 16000` for the model-specific buffer path. `input_audio_buffer.commit` is used to end/force a turn. Pure frame input commonly yields `response.listen`; it does not guarantee an answer on every frame.
- `session.update` must be sent with `?autostart=0` when client instructions are provided; otherwise the server autostarts a default session before accepting the update and returns `instructions_update_unsupported`. Task text is injected with `extra_body.duplex_initial_user_text`.
- MiniCPM native duplex has no declared tool support. EagleHound currently keeps Body compatibility by parsing an explicit `ACTION {"name":"...","arguments":{...}}` line from streamed text, but this is a temporary application-level convention, not server-side function calling.

## 2026-12-18 第二轮：真实闭环验证通过

- 真实闭环已跑通：Windows 屏幕 PNG 采集 -> MiniCPM-o duplex WebSocket -> 模型输出 `ACTION {"name":"press_key","arguments":{"key":"right","duration":0.3}}` -> 客户端解析 -> GameBody 执行（录制驱动验证 down:right/up:right）。探针：`.agent-workbench/tools/realtime_action_probe.py`。
- 关键修复：
  - `WindowsScreenCapturer` 默认输出 PNG（纯标准库 zlib 编码，`_encode_png`），MiniCPM duplex 只收 JPEG/PNG，BMP 会被拒。
  - 窗口标题先精确匹配再子串枚举（`_find_window`），通用不绑死游戏。
  - `tool_mode=none` 能力协商：不再回传 `function_call_output`（服务端会报 invalid），动作结果靠后续画面反馈。
  - ACTION 行在 `response.done`/`response.listen` 时强制 flush，模型不带结尾换行也能解析。
  - 提示词改为携带每个工具的 JSON schema + 示例，模型一次即输出合规 ACTION。
- GUI 已接真实身体：`run_gui(ws_url=..., window_title=..., keymap_path=...)`，env `EAGLEHOUND_WS_URL / EAGLEHOUND_WINDOW_TITLE / EAGLEHOUND_KEYMAP`；WS 后端观察间隔 200ms（5Hz），HTTP 仍 1s。
- 实测单动作回合端到端约 6-10s（含视觉编码与生成），远高于 5Hz 决策目标；帧输入是 5Hz，但模型决策频率受限于每回合生成时间。下一步性能方向：缩短输出（max_output_tokens 已 128）、eager->graph、或减小截图分辨率。
- 定向测试 19 passed；ruff 通过。

## 2026-12-18 第三轮：延迟优化实验与引擎边界

- 采集器新增 GDI StretchBlt 硬件缩放（`max_side`，默认 768，纯标准库）。实测：
  - 全屏原尺寸：首 token ~6s+，动作完成 ~6-10s。
  - max_side=768：首 token 1.73s，动作完成 4.47s。
  - max_side=448：首 token 1.69s，动作完成 3.55s。
  - 结论：视觉编码曾是大头，缩图后瓶颈变为 eager 解码（~20 tok/s）+ duplex 1s 单元边界。
- CUDA graph 尝试两次均 OOM：图池固定 ~7.04GiB，`compilation_config.cudagraph_capture_sizes:[1,2,4,8]` 覆盖未生效（duplex 路径疑似强制全量捕获）。 weights 16.8G + 激活 3.5G + 图 7G 已超 0.90*32G 预算，单卡无解；双卡拆分时 GPU2 被其他组员占用，按共享规则放弃。
- 已回退到验证可用的单卡 eager 配置（`minicpm_game_eager_backup.yaml` -> `minicpm_game.yaml`，GPU5，端口 8092）。
- 引擎级结论（支持用户的 basalt/qwen4-35B 改造决策）：
  1. MiniCPM-o duplex 的 1s 单元边界是模型结构决定的，客户端无法绕过；要 <200ms 决策必须改引擎/模型。
  2. vLLM-Omni duplex 的 CUDA graph 捕获尺寸不可配置（或配置未透传），32GB 卡开图即 OOM；改造点之一是让图捕获尺寸可配/按需。
  3. eager 解码 ~20 tok/s 是 30B-A3B 在 5090 上的实测下限附近；更小/量化 thinker 或 basalt 式结构是正路。
- 探针支持 `EAGLEHOUND_MAX_SIDE` 环境变量；GUI 默认 768。
- 回退后复测：服务恢复，闭环再次成功（首 token 3.77s / 动作 6.64s，本次含第二帧并发提交，波动较大；此前稳定值 1.7s / 3.5-4.5s）。模型在动作完成后自发追加了一轮画面描述回合，证明原生 auto_response 在持续视觉流上工作。
- 当前稳定可用配置：GPU5 单卡 eager，`/root/eaglehound/minicpm_game.yaml`，端口 8092。图模式实验配置保留在 `minicpm_game_graph2gpu.yaml` 供改造时参考。
