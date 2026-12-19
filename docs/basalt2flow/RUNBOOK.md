# Basalt2Flow 完整部署与联调运行手册

## 0. 复现 Basalt 推理引擎（首次部署或换机）

若目标机器尚未构建改造版 Basalt，可从上游基线 `68de86b` 应用本仓库导出的 8 个补丁：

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

先确认空闲 GPU，将 `--gpu` 替换为空闲卡号：

```bash
ssh -p 22009 root@10.13.0.9
nvidia-smi --query-gpu=index,memory.used,memory.total,utilization.gpu --format=csv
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

> 默认运行在**影子模式**（只打印动作不注入 OS 键鼠）；确认动作合理后添加 `--live-input` 接管键鼠。运行中随时按 **`F12`** 紧急急停并松开全部按键，终端输入中文回车可随时实时插话打断。

```powershell
cd E:\EagleHound

# 1) Bilibili 实时观影 + 播控 + 平滑拖进度条
.\native\build\eaglehound_flow.exe --profile .\profiles\bilibili_watch --monitor 0 --live-input

# 2) Minecraft 3D 第一人称开放词汇导航（OVON 桌面预演）
.\native\build\eaglehound_flow.exe --profile .\profiles\minecraft_nav --monitor 0 --live-input --focus-guard "Minecraft"

# 3) CS2 离线靶场（必须 Steam 启动项加 -insecure，严禁连接 VAC 在线服务器！）
.\native\build\eaglehound_flow.exe --profile .\profiles\cs_range --monitor 0 --live-input --focus-guard "Counter-Strike"

# 4) 围棋 1280p 读盘与落子
.\native\build\eaglehound_flow.exe --profile .\profiles\go_board --monitor 0 --live-input

# 5) 通用桌面控制 / 纯画面观察
.\native\build\eaglehound_flow.exe --profile .\profiles\desktop_control --monitor 0 --live-input
.\native\build\eaglehound_flow.exe --profile .\profiles\hollow_knight --monitor 0
```

---

## 6. 备选：Python GUI 工作台与离线压测

```powershell
cd E:\EagleHound
$env:EAGLEHOUND_BASALT_URL = "ws://127.0.0.1:18093/v1/stream/session"
$env:EAGLEHOUND_COMPACT_EVERY = "80"
uv run python -m eaglehound.agent_app

# 无 GUI 合成帧压测（验证 C++20 客户端与 5090 端到端帧率）
.\native\build\eaglehound_flow.exe --profile .\profiles\minecraft_nav --synthetic 12
```
