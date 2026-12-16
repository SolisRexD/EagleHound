# 2026-12-16 开发起点

## 2026-12-16 晚：vLLM-Omni 安装已按用户要求暂停

- 用户个人容器内已有 CUDA 13.0（`/usr/local/cuda` 指向 `/usr/local/cuda-13.0`）、Python 3.12.3 和 `/root/.local/bin/uv`。用户确认已有代理；本次非交互 SSH 未确认代理生效。下次先确认代理用法和下载速度，勿重装系统 CUDA，勿提交代理地址、凭据或 SSH 配置。系统 CUDA 与虚拟环境所需的 PyTorch 等依赖是两回事。
- 容器已有 `/root/vllm-omni`，官方仓库浅克隆，标签 `v0.34.0`，提交 `06a28821a7f72bdb436c3df656b10f67fded0846`，detached HEAD，源码未改。独立环境为该目录下的 `.venv`，不要重复克隆或清缓存。未改 EagleHound 运行代码。
- 目标为可编辑安装 vLLM-Omni，匹配 `vllm==0.34.0`、`torch==2.14.0`。先尝试 cu130 下载源，后尝试 PyPI；按要求中断后已确认该目录无运行中的 uv 进程。停止时 `.venv` 可查到 `vllm-omni==0.34.0` 元数据，未查到 `vllm` 和 `torch`，**安装不完整**。未启动服务、下载模型权重或使用 GPU。
- 待用户决定继续后：进入上述目录，先用 `.venv/bin/python` 和 `uv pip check --python .venv/bin/python` 核对现状；确认代理与包源再补齐依赖。随后隐藏 GPU 验证导入和 `tests/entrypoints/openai_api/test_serving_video_stream.py` 的 CPU 测试。容器源码内 `docs/serving/video_stream_api.md` 描述了视频输入和 `video.frames.consumed` 事件。真实模型测试另行按共享 GPU 规则申请。

## 流式 Agent 交接（设计阶段）

- 下一轮从 `docs/agent.md` 开始。保留 `--live` 作对照，优先验证同一 Agent 途中改动作和用户改目标，不添加独立观察模型。尚未接入 vLLM-Omni。推理使用个人容器，不是仿真容器或宿主机；连接信息见本机 `.agent-workbench/STATE.local.md`（不提交）。
- 一次本机 MuJoCo 无里程计探测：从默认起点以 24 Hz 右转 π 共 48 步。公开 RGB 中仅第 13–35 步检出红色像素（R > 60 且 R > 3G、R > 3B）。若第 12 步发起推理、第 36 步才再次取最新帧，会遗漏途中线索。下一轮应区分「不积压推理请求」与「丢弃途中画面」，用近期抽帧对照只看最新帧。这不是模型识别或叫停结果。

## 项目与环境

- 初始目录为空。现已实现第一轮本地框架。运行入口和测试命令见 README.md，接口与并行分工见 docs/mvp.md。
- Windows 11，i7-14650HX，约 32 GiB RAM，RTX 5070 Ti Laptop 12 GiB。默认 Python 3.14.7，建议本地用 uv 的 3.12.14 对齐远端。
- 用户确认相邻目录 E:\Study\isaacsim 中的部署说明部分过时，待更新。已通过 SSH 只读检查容器 isaac-sim-6，/isaac-sim/VERSION 为 6.0.1-rc.7+release.42383.32955d8d.gl，python.sh 为 3.12.13，可见 8 张 RTX 5090。未分配 GPU，未启动仿真或串流。
- 相机示例位于 /isaac-sim/standalone_examples/api/isaacsim.sensors.experimental.rtx/camera_opencv_pinhole.py。远端访问实验室网关模型列表未认证返回 401。真实图像请求与模型路由待验证。
- 项目自有 uv 环境、MuJoCo 3.11.0、Python 3.12.14。代码 86995cd 的固定动作演示为 4 轮，目标画面占比从 0 到 25.84%，终点水平距离 0.95 m，评分通过。真实 HTTP 回环验证图像和历史，服务返回预设动作，未验证外部模型的自主搜索。
- Epic 安装清单显示 UE 5.8.2，编辑器文件存在，未启动。用户说明 Gazebo 尚未配置，本机当前终端未找到 gz 和 ros2 命令。

## 2026-12-16 无里程计与公开工作日志

- 模型端的里程计与实测位移都可缺失。不要积分请求航点来伪造已执行距离。无里程计不等于真机具备执行相对航点的能力。MuJoCo 通过内部状态执行，评估端另存实际轨迹。
- 本机非提交数据：首次多路由报告在 `runs/lab-survey-20261216/index.html`。8 个无回复末帧均为 ReadTimeout，已更新本地报告文字。不要将末帧独立复核视作原始决策依据。
- 版本 5fd0e52 的无里程计 2×2 对照在 `runs/visual-journal-20261216/index.html`。8 局、52 个回复，2 次只写工作记录，50 个有效决策。后续修复单行记录缺少动作的反馈及约 60° 舍入误报，未覆盖原实验。首批 8 局未显著触发提前停下，不能证明日志或间隔带来性能增益。
- 同一报告附旧轨迹补采样。9 局未达到可见阈值，1 局无动作，8 局补采 858 个姿态，只有 m38 的第 4 次运动中达到阈值。按旧指令重放时 60° 间隔取得与该中间采样相同的 RGB。仅为重放，不能当作新增模型成功案例。
- 41 项测试及 Ruff 通过，固定动作演示 4 轮通过。真实模型实验仅限本地仿真和授权的图文接口，未接入实机。运行方式见 README。

## 2026-12-16 连续相机与独立观察员

- `--live` 在相机时钟上执行有限轨迹，主请求仅在静止时发起；`--watch-after` 让最多一条途中请求观察新图、暂停本段。静态 MuJoCo 才按位姿缓存 RGB：曾遇到同位姿重复渲染仅一个颜色通道相差 1，导致两次重新决策。不得把这个优化推广到动态场景。无里程计不积分航点；独立判分不参与采样。
- 本地非提交报告 `runs/live-eval-20261216/index.html` 含各局逐帧回放和 `admin.md`。组内 qwen4-max 单独 7 轮 0.841 m，半速配本地观察员 8 轮 1.086 m，均通过；后者 15/19 次观察及时有效，均为继续。纯本地 8B 的一局把途中出现的目标当作当前可见；另一局第 12 轮观察员确实中断旋转，已用完预算。不要把固定扫视、半速或开发阶段未提交版本合为同一基准。早期 run.json 的 git 仅代表当时 HEAD；已增加 +dirty 标记。
- 网关的 GPT-6.3 Astra 实测顺序 WebSocket 两轮图文成功，收到 response.created 后追加文字或图文的 response.steer 均返回 409 response_in_progress，指定 Realtime 握手 403。它们不是对官方能力或所有账号的判断。本次应用仍只依赖普通图文 Responses 接口。
- 55 项 pytest 和 Ruff 通过；真实 MuJoCo 无里程计连续相机演示 4 轮通过。隐藏 Tk 窗口注入按键验证移动、取消和主动失败；Node 模拟 DOM 验证播放、跳过等待和拖动，未人工验收桌面体验。本次临时本地模型服务退出前确认空闲，已释放。没有启动实机、修改网关或分配远程 GPU。

## 2026-12-16 视角记忆与换机交接

- 入口见 `docs/handoff.md`。同步与连续相机共用 `--spatial`；历史机位只来自公开里程计，不把请求当作运动测量。严格重复的 PNG 可唤回旧笔记，不等于同一机位或视觉定位。
- 本地 `runs/spatial-probe-20261216/index.html` 含 9 条首图测试、288 条动作诊断和 3 局未通过的本地 8B 搜索。换机用 `.agent-workbench/tools/motion_probe.py` 重跑，保留其中 272 条当前版动作题及 9 条首图问题；不复刻同向索引加入前的 16 条中间版题目。
- 本轮受影响的 harness、live、spatial、loopback 共 32 项通过，Ruff 通过。对照结论与限制见交接文档。切勿将合成理想里程计的问答分数视作无里程计导航成功率。
