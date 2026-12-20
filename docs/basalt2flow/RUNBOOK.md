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
