# 2026-12-16 开发起点

## 2026-12-16 晚：vLLM-Omni 安装已按用户要求暂停

- 用户个人容器内已有 CUDA 13.0（`/usr/local/cuda` 指向 `/usr/local/cuda-13.0`）、Python 3.12.3 和 `/root/.local/bin/uv`。用户确认已有代理；本次非交互 SSH 未确认代理生效。下次先确认代理用法和下载速度，勿重装系统 CUDA，勿提交代理地址、凭据或 SSH 配置。系统 CUDA 与虚拟环境所需的 PyTorch 等依赖是两回事。
- 容器已有 `/root/vllm-omni`，官方仓库浅克隆，标签 `v0.34.0`，提交 `06a28821a7f72bdb436c3df656b10f67fded0846`，detached HEAD，源码未改。独立环境为该目录下的 `.venv`，不要重复克隆或清缓存。未改 EagleHound 运行代码。
- 目标为可编辑安装 vLLM-Omni，匹配 `vllm==0.34.0`、`torch==2.14.0`。先尝试 cu130 下载源，后尝试 PyPI；按要求中断后已确认该目录无运行中的 uv 进程。停止时 `.venv` 可查到 `vllm-omni==0.34.0` 元数据，未查到 `vllm` 和 `torch`，**安装不完整**。未启动服务、下载模型权重或使用 GPU。
- 待用户决定继续后：进入上述目录，先用 `.venv/bin/python` 和 `uv pip check --python .venv/bin/python` 核对现状；确认代理与包源再补齐依赖。随后隐藏 GPU 验证导入和 `tests/entrypoints/openai_api/test_serving_video_stream.py` 的 CPU 测试。容器源码内 `docs/serving/video_stream_api.md` 描述了视频输入和 `video.frames.consumed` 事件。真实模型测试另行按共享 GPU 规则申请。

## 流式 Agent 交接（设计阶段）

- 当前主架构见 `docs/architecture.md`：三块分别是推理、智能体程序、身体抽象。推理基于容器内 vLLM-Omni；智能体兼容流式推理和普通 API，普通 API 是文明 VI 等低频游戏的正式后端，不是旧接口兼容旁路；身体提供观察、工具、执行反馈，并在内部处理动作控制与快速反应/安全规则。旧 `core/live/harness/model` 允许迁移，不维护第二套主循环。`docs/agent.md` 保留为早期草案，下一轮以三块架构为准。
- 远端 `lab-09-dyy:/root/vllm-omni` 已续接并提交安全启动器，提交 `63bd50cc711b757352e46a0a1c6cb31dd05e7f1f`。当前环境已确认 `vllm==0.34.0`、`vllm-omni==0.34.0`、`torch==2.14.0+cu130`、Python 3.12.3；选择的首个权重是官方支持的 `Qwen/Qwen3-Omni-30B-A3B-Instruct`，未下载权重、未启动服务。`/root/vllm-omni/tools/launch_qwen3_omni_safe.sh` 默认 dry-run，要求 2 张 GPU、每卡至少 28 GiB 空闲；检查到 8 张卡均有计算进程或归属不明，因此安全拒绝启动，不杀进程。
- 2026-12-17 用户确认 GPU3 空闲后，直连 `root@10.13.0.9:22009` 复核：GPU3 UUID 为 `GPU-65b7ecd9-a6bb-b087-8492-051076f1be14`，约 31.4 GiB free、无计算进程。已向 `/root/vllm-omni` 发起一次单卡 `Qwen/Qwen3-Omni-30B-A3B-Instruct` 启动（`CUDA_VISIBLE_DEVICES=3`，端口 8091，日志 `logs/qwen3-omni-gpu3.log`）；截至记录时服务端口尚未监听，SSH 响应变慢，仍需容器恢复后确认加载成功或显存/下载失败。未重复启动、未触碰其他 GPU。
- 同日稍后容器恢复响应，GPU3 仍为 `504 MiB used / 32103 MiB free` 且无计算进程，确认上一次单卡启动未成功。用户反馈当前有多张空闲卡后，又发起一次由安全启动器自动挑选两张空闲卡的后台启动（端口 8091，日志 `logs/qwen3-omni-launch.log`）；截至当前端口仍未监听，远端 `nvidia-smi`/SSH 再次出现长时间阻塞，未再重复启动。
- 端口判断修正：此前从本机访问 `http://10.13.0.9:8091` 只验证了容器/宿主机外部是否暴露 8091，不能证明容器内 `127.0.0.1:8091` 没有服务。后续应优先在容器内用 `curl 127.0.0.1:8091/health`，或建立 `ssh -L 本地端口:127.0.0.1:8091 -p 22009 root@10.13.0.9` 隧道再测；若使用实验室 `pt` 转发，则确认其主机端口与容器端口的映射关系。
- 后续实际尝试容器内 `curl/ss/pgrep` 检查时，SSH 能建立连接但远程命令持续不返回；因此目前仍不能把“外部端口未暴露”解释为“容器内无服务”，也不能确认 vLLM 进程状态。
- 2026-12-17 自动排查已定位启动根因：宿主机 `lab-09-dyy` 容器正常运行，但经容器 SSH 的远程命令链异常；通过宿主机 `docker exec lab-09-dyy` 可正常检查和启动。第一次失败是 `docker exec` 环境 `PATH` 为空，找不到实际安装在 `/root/vllm-omni/.venv/bin/vllm` 的命令。第二次失败是容器无代理，日志报 `[Errno 101] Network is unreachable` 访问 Hugging Face。
- 宿主机 `mihomo` 的混合代理 `0.0.0.0:7890` 可由容器网关 `172.25.0.1:7890` 访问；已用该代理验证 Hugging Face 可达。当前 vLLM 已通过 `CUDA_VISIBLE_DEVICES=2,3` 启动，进程 PID `19035`，正在下载/加载 `Qwen/Qwen3-Omni-30B-A3B-Instruct`；日志 `logs/qwen3-omni-proxy.log` 已无网络错误，模型缓存约 5.0 GiB，端口 8091 尚未监听，仍在初始化。
- 随后用户要求停止慢速下载并换镜像/梯子：已停止 PID `19035`，确认 GPU2 已被其他进程占用；空闲卡改为 GPU3、4、5、6、7。测试 `hf-mirror.com` 可访问但对该模型元数据返回 308 重定向到 Hugging Face，最近 30 秒缓存无增长，因此又停止镜像启动进程，当前未保留 vLLM 进程。已有部分模型缓存和多个 `.incomplete` 分片可续传。宿主机没有可识别的 `magic on` 命令入口；现有可用网络入口是宿主机 mihomo `:7890`。
- 保留 `--live` 作对照，优先验证同一 Agent 途中改动作和用户改目标，不添加独立观察模型。推理使用个人容器，不是仿真容器或宿主机；连接信息见本机 `.agent-workbench/STATE.local.md`（不提交）。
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

## 2026-12-17 Agent 主路径已实现

- `eaglehound.agent_app` 现在是新的交互主路径：`Agent` 统一处理用户插话、工具调用、动作取消和迟到输出过滤；`Body` 隔离观察与执行；`InferenceSession` 统一普通请求/响应与 SSE 流式事件。
- `python -m eaglehound --desktop` 无配置启动离线假身体 GUI；配置 `EAGLEHOUND_BASE_URL` / `EAGLEHOUND_MODEL` 后由 `HTTPInferenceSession` 连接 Responses 或 Chat Completions endpoint，`--stream` 开启 SSE。
- 旧 `--live` MuJoCo Harness 保留为实验回放/独立评分基线；迁移边界和下一步 Body 适配见 `docs/agent-ui.md` 与 `docs/architecture.md`。
- 2026-12-17 验证：Ruff 全仓相关代码通过，pytest 69 项通过。

## 2026-12-17 Agent/Body 三块原型整合

- `eaglehound/agent_app` 已形成新交互主路径：`Agent`、`InferenceSession`、`StandardAPIAdapter`、`HTTPInferenceSession`、SSE 事件、Tk GUI 和离线 Fake 实现；普通请求/响应后端与流式后端共用同一 Agent 语义。
- `eaglehound/agent_app/game_body.py` 提供当前唯一桌面游戏 Body 原型：Windows 截图、`SendInput` 键鼠、可配置逻辑键位、动作超时自动松键和取消时释放；已清理未接入的第二套 `eaglehound/body/` 原型。
- 游戏联调已暂停，尚未打开空洞骑士，也未对真实桌面发送输入。下一次联调前需要用户确认游戏窗口标题、焦点和键位配置；先用 Fake 后端继续开发。
- 旧 `core.py`、`live.py`、`harness.py`、`model.py` 仍是历史实验路径，尚未完全迁移；暂时保留用于 MuJoCo 回放和评分基线。下一步应将 MuJoCo 执行适配为新 Body，并让新 Agent 成为唯一决策循环，再删除重复入口。
- 本轮本地验证：`uv run --frozen python -m pytest -q` 通过 69 项；`uv run --frozen ruff check eaglehound tests` 通过。

## 2026-12-17 游戏联调暂停

- 用户已退出《空洞骑士》，当前没有进行真实窗口截图、键鼠注入、多屏坐标、窗口焦点或改键验证。后续需要这些验证时先通知用户打开游戏。
- 本地 Agent/InferenceSession/Body 原型和离线测试已完成；远端 vLLM-Omni 安全启动器保持 dry-run，GPU 仍需后续重新检查。
