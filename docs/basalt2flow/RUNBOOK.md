# Basalt2Flow 完整部署与联调运行手册

## 0. 复现 Basalt 推理引擎（首次部署或换机）

若目标机器尚未构建改造版 Basalt，可从上游基线 `68de86b` 应用本仓库导出的 8 个补丁。**这只复现到 `f58aa05`**；双流实验使用 `E:\basalt` 的 `basalt2flow` 工作树，未包含在旧补丁中，详见[双流报告](benchmarks/dualstream.md)。

```bash
git clone https://github.com/jesdga95/basalt.git
cd basalt
git checkout -b basalt2flow 68de86b
git am /path/to/EagleHound/docs/basalt2flow/basalt_patches/*.patch

# 单模型快速编译（仅编译 qwen4exp，RTX 5090 + CUDA 13.1）
CUDACXX=/usr/local/cuda/bin/nvcc cmake -B build-qwen4 -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DBASALT_MODELS=qwen4exp
cmake --build build-qwen4
build-qwen4/bin/basalt doctor
```

---

## 1. 服务器端（RTX 5090）启动流式推理服务

先用命令行核对显存、UUID 和进程，每次重新选定一张空卡；示例中的 5 不是固定分配。使用 `CUDA_VISIBLE_DEVICES` 按 UUID 选卡时，进程内用 `--gpu 0`。启动前确认所在源码目录与二进制确实是要测的版本。

```bash
ssh -p 22009 root@10.13.0.9
nvidia-smi --query-gpu=index,uuid,memory.used,memory.total,utilization.gpu --format=csv
/usr/bin/nvidia-smi -i 5 --query-compute-apps=pid,process_name,used_memory --format=csv
cd /root/basalt
bin/basalt serve /root/models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt \
  --gpu 5 --kv int8 --ple-io ram --max-context 32768 \
  --vision resident --grammar --tail-role-token 8678 --prompt-cache-root 64 --port 8093
```

看到 `weights loaded` 与 `ready http://127.0.0.1:8093/v1` 即就绪。实验完毕务必 `Ctrl+C` 或 `kill` 终止进程并用 `nvidia-smi` 确认显存释放。

---

## 2. 本地 SSH 端口转发隧道（另开终端保持运行）

```powershell
ssh -p 22009 -L 18093:127.0.0.1:8093 -N root@10.13.0.9
```

---

## 3. 编译 Windows C++20 原生客户端（`eaglehound_flow.exe`）

> 修改过任意 `.hpp` 头文件时，务必先删除 `native\build` 做全量重编译（避免 VS2022 中文 `/showIncludes` 下 Ninja 漏编头文件）。

```powershell
cd E:\EagleHound
if (Test-Path native\build) { Remove-Item -Recurse -Force native\build }
cmd /c native\build.cmd
```

构建完成后自动运行 `eaglehound_native_tests.exe`，输出 `ALL NATIVE CORE UNIT TESTS PASSED!` 即通过。

---

## 4. 3D / FPS 鼠标灵敏度 1 秒标定（无需连接推理服务端）

先切入 Minecraft 或 CS2 离线练枪图，运行：

```powershell
cd E:\EagleHound
.\native\build\eaglehound_flow.exe --calibrate-mouse 600
```

倒计时 3 秒后以 500Hz 微步发送 600 counts 水平位移。观察准星移动的屏宽比例 `f`（如半屏 `f = 0.5`），将 `counts_per_screen_x = 600 / f` 写入对应 `profile.toml` 的 `[mouse]` 段（`counts_per_screen_y` 取其 `9/16`）。

---

## 5. 启动各实时任务场景（单本地 Qwen4-35B）

> 以下命令使用**影子模式**。屏幕模式只有在明确授权、确认目标窗口与动作范围并设置 `--focus-guard` 后才可使用 `--live-input`。**`F12`** 紧急急停，终端输入文字回车插话。浮点坐标上下界不能仅依赖模型 Grammar。

```powershell
cd E:\EagleHound

# 1) Bilibili 实时观影 + 播控 + 平滑拖进度条
.\native\build\eaglehound_flow.exe --profile .\profiles\bilibili_watch --monitor 0

# 2) Minecraft 3D 第一人称开放词汇导航（OVON 桌面预演）
.\native\build\eaglehound_flow.exe --profile .\profiles\minecraft_nav --monitor 0

# 3) CS2 离线靶场（必须 Steam 启动项加 -insecure，严禁连接 VAC 在线服务器！）
.\native\build\eaglehound_flow.exe --profile .\profiles\cs_range --monitor 0

# 4) 围棋 1280p 读盘与落子
.\native\build\eaglehound_flow.exe --profile .\profiles\go_board --monitor 0

# 5) 通用桌面控制 / 纯画面观察
.\native\build\eaglehound_flow.exe --profile .\profiles\desktop_control --monitor 0
.\native\build\eaglehound_flow.exe --profile .\profiles\hollow_knight --monitor 0

# 6) Windows 10 2004+ 单窗口客户区，标题子串必须唯一
.\native\build\eaglehound_flow.exe --profile .\profiles\minecraft_nav --window "Minecraft"
```

`--window` 或 `[capture].window_title` 使用 Windows Graphics Capture，强制影子模式，不与校准、合成帧或真实输入混用。最小化、窗口丢失、尺寸变化或匹配不唯一时停止，不回退到全屏。双帧模式下 `prefetch = true` 自动启用单步预取；`--no-prefetch` 可关闭。首轮、长解码和规划轮保留原事件触发策略。

---

## 6. 备选：Python GUI 工作台与离线压测

```powershell
cd E:\EagleHound
$env:EAGLEHOUND_BASALT_URL = "ws://127.0.0.1:18093/v1/stream/session"
$env:EAGLEHOUND_COMPACT_EVERY = "80"
uv run python -m eaglehound.agent_app

# 无 GUI 合成帧压测（验证 C++20 客户端与 5090 端到端帧率）
.\native\build\eaglehound_flow.exe --profile .\profiles\minecraft_nav --synthetic 12

# MuJoCo 仿真：同一 Basalt 会话处理决策和途中观察，不控制真实设备
uv run --frozen --extra realtime --extra mujoco python -m eaglehound --basalt-url ws://127.0.0.1:18093 --watch-after 0.16 --max-turns 24 --view

# 离线分析日志，排除每局前三轮
uv run --no-sync python .agent-workbench/tools/native_metrics.py --warmup 3 --group-by run,vis_tokens,action
```

仿真以 `result.json` 的 `success` 和私有评估为准，模型输出 `found` 不代表已达标。原生日志口径见[指标说明](benchmarks/native_metrics.md)。

## 7. Route B 客户端与离线回放

原生端 `--vision-mode`、Python `BasaltFlowSession(vision_mode=...)` 和 GUI 环境变量 `EAGLEHOUND_VISION_MODE` 默认均为 `off`，保留原传帧方式。显式选 `b` 后按 `ready.capabilities` 协商。视觉模式由服务进程决定。

| 服务声明 | 请求 `b` | 请求 `a2` |
|---|---|---|
| `vision_b236` | B，236 行 | 拒绝 |
| 无压缩器标志 | 回退 A2，224 行 | A2，224 行 |
| `vision_b160`、新旧标志冲突或能力字段类型错误 | 送帧前拒绝 | 送帧前拒绝 |

两端投递 1024×576 RGB24 或 JPEG，时间戳按毫秒严格递增。`vision_offer` 后紧跟二进制图像，`vision_latch` 返回的 `frame_ok` 必须匹配协商结果才能发 `step`。236 行包包含 16 行历史和 220 行当前网格，BF16 共 966,656 字节。A2 依赖服务已有的异步视觉通道，若回执不匹配则停止该轮。旧版引擎需要换进程。

原生终端、Python GUI 和两端的 `transcript.jsonl` 记录 `vis_tokens`、`comp_ms`（取自 `compress_ms`）、`xfer_ms`、`vit_hz`、`dec_hz`。ViT Hz 取回执 `completed` 增量除以回执时间差，Dec Hz 统计实际完成的视觉决策。每个窗口的首次采样及缺失的时延记为 `null`。A2 缺少压缩耗时是正常情况。

已有授权服务时，可用合成帧或本地视频观察模式连接。以下命令会向指定服务发送图像。

```powershell
.\native\build\eaglehound_flow.exe --profile .\profiles\desktop_general --vision-mode b --synthetic 12 --no-gamepad
$env:EAGLEHOUND_BASALT_URL = "ws://127.0.0.1:18093/v1/stream/session"
$env:EAGLEHOUND_VISION_MODE = "b"
$env:EAGLEHOUND_VIDEO_PATH = "C:\clips\subtitled.mp4"
uv run --frozen --extra realtime python -m eaglehound.agent_app
```

### 零卡冒烟

从仓库根目录运行。视频用 PATH 中的 FFmpeg 软解并按目标帧率预采样，原生字幕随画面保留。GUI 可传单张 PNG/JPEG 或按文件名循环读取的截图目录。只读取指定输入，不执行模型动作。默认启动本机模拟 WS，显式传 `--url` 时才将素材送给指定服务。每个素材单独建会话，使用精确 latch；没有引擎级逐帧 WAIT 屏障，不用于独立帧对的有序基准。

```powershell
uv run --frozen --extra realtime python -m eaglehound.stream_smoke --mc C:\clips\vpt.mp4 --gui C:\clips\gui --subtitled C:\clips\subtitled.mp4 --start 1 --frames 24 --fps 24 --mock b --expect b
uv run --frozen --extra realtime python -m eaglehound.stream_smoke --gui C:\clips\desktop.png --mock a2 --expect a2
```

默认日志在 `runs/smoke_<时间戳>/`，可用 `--out` 另指定空目录。逐源写入并回读 JSONL；失败时返回非零。检查协商、最终序号、至少两次决策、源频率偏差 ≤15% 和 P95 节拍偏差 ≤一帧。MC 至少三次合法决策、至少两种 `m/j/a` 组合，最高占比 ≤95%。GUI 和字幕只检查观察响应。模拟器使用脚本化响应和固定耗时，仅验证协议、统计与落盘，不能据此判断模型质量或 GPU 性能。

### 本地验证记录（2026-12-26）

- 已删除 `E:\EagleHound\native\build`，执行 `cmd /c E:\EagleHound\native\build.cmd`，MSVC Release 全量构建 17/17，原生核心测试通过。`native/tests/mock_session.py` 共 20 项通过。末帧处理调整后增量构建通过，原生核心与 3 项视觉 WS 测试通过。
- `D:\NVIDIA\python.exe -m pytest -m "not simulation"` 共 149 项通过，17 项仿真测试排除。`uv lock --check --offline` 通过。
- 回环日志位于本机 `.agent-workbench/verification/track3_smoke/`。原始 MC VPT 建房片段、合成桌面截图和原生字幕片段各送 24 帧，B 模拟服务的源频率依次为 23.67、23.70、23.76 Hz。MC 收到 5 种脚本动作，最高占比 20.83%。同一截图在无压缩器模拟服务回退至 A2，24 帧、23.98 Hz。四份日志均回读通过。
## 8. Compact desktop and Go-board control

The client accepts compact RIL actions in shadow mode and through the existing
WS action adapter. Examples are `«click!0.42,0.51»`, `«scroll!-2»`,
`«key!ctrl+l»`, `«type!"search text"»`, and `«wait!»`. The adapter reports
`elapsed_ms_since_last_action` and `last_action` with each observation so the
model can wait for a new frame before repeating a click. JSON actions remain
the compatibility format.

Desktop and Go-board profiles require normalized coordinates measured from the
newest frame. The Go-board profile requires re-measuring the outer intersections
after resize or browser navigation. All automated tests use a mock sink and do
not register global hooks, open a microphone, move the cursor, or change the
clipboard.

### Acknowledgements

The compact interaction design is informed by the engineering ideas described
in FlashCUA (CMU L3, 2026, Apache 2.0). This repository contains an independent
implementation integrated with the existing EagleHound safety and shadow-mode
contracts.


## 9. Offline voice commander

The voice path is localhost-only and keeps the flow process in the background.
The automated path uses WAV/PCM fixtures, a mock push-to-talk state machine, and
the TCP loopback receiver. It does not open a microphone, register a global hook,
show a window, or inject OS input.

Start a headless receiver with:

```powershell
.\native\build\eaglehound_flow.exe --profile .\profiles\desktop_control --local-cmd-port 18101
```

Exercise the loopback path with an offline fixture:

```powershell
D:\NVIDIA\python.exe scripts\voice_commander.py --audio tests\fixtures\voice\click_settings.wav --text "click settings" --port 18101
```

The optional manual live runner uses a local sherpa-onnx SenseVoice or Paraformer
model with Always-On adaptive RMS VAD (`F8` toggles mute; pass `--ptt` for push-to-talk).
It is deliberately gated and is for a user-started session only:

```powershell
$env:EAGLEHOUND_VOICE_ALLOW_LIVE = "1"
.\.venv\Scripts\python.exe scripts\voice_commander.py --live --model .\models\asr\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17\model.int8.onnx --tokens .\models\asr\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17\tokens.txt --language zh --port 18101
```

The local CPU runtime is installed in `.venv` as `sherpa-onnx==2.0.4`. The pinned
SenseVoice-small INT8 package is stored under
`models/asr/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/`. The offline
archive SHA256 is `7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e`.
Chinese fixture `test_wavs/zh.wav` decoded as `开饭时间早上九点至下午五点`. Ten
repeated CPU decodes had a warm P95 of about 127 ms and a cold-start maximum of
about 1.37 s. A loopback probe received the JSON voice command in 4.82 ms. This
remains offline evidence. Live microphone and global hotkey use stay opt-in.
