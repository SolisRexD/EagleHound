# EagleHound · 鹰犬

左牵黄，右擎苍。

Different Bodies. One Mind.

EagleHound 是面向具身智能研究的运行框架。第一版围绕自然语言目标搜索，用第一人称图像、身体能力和运动反馈驱动多轮决策。当前提供 MuJoCo 室内场景、同步与连续相机两种运行方式、兼容 Responses 的图文接口与独立判分。

**换机器继续实验：** [教研室交接与复现](docs/handoff.md) · 包含离线自检、模型接入、视角记忆对照和动作理解诊断。

**Agent Workbench 已提供：** 可取消的 Agent 会话、普通 Responses API / SSE 流式适配，以及支持用户插话的 Tk 工作台。架构说明见 [三块架构](docs/architecture.md)。

**Basalt2Flow 高频流式推理与 C++20 原生控制（`basalt2flow` 分支）：** 详见 [当前进度与并行开发规划](docs/basalt2flow/PROGRESS_AND_PARALLEL_PLAN.md) · [部署与联调手册](docs/basalt2flow/RUNBOOK.md) · [Basalt 引擎补丁栈](docs/basalt2flow/basalt_patches/)。

| 起点 · 第一人称 | 转向后 · 第一人称 | 结束时 · 仅评估端 |
| --- | --- | --- |
| ![起点视野中的蓝箱](docs/images/start.png) | ![桌下的红箱](docs/images/table.png) | ![机器人轨迹俯视图](docs/images/track.png) |

上图来自固定动作的离线演示。它可验证渲染、运动和评分，不能用于推断模型能力。

## 本地运行

需要 Git、uv 和可用的 OpenGL 渲染环境。以下命令在项目根目录执行，开发环境使用 Python 3.12。

```sh
git clone git@github.com:SolisRexD/EagleHound.git
cd EagleHound
uv sync --frozen --extra mujoco
uv run --frozen --extra mujoco python -m eaglehound --demo
```

### Agent Workbench

工作台不依赖 MuJoCo。它把用户对话、模型增量输出、当前状态和动作日志分栏显示；新消息会立即取消旧请求，迟到的模型输出不会继续触发动作。

```powershell
$env:EAGLEHOUND_BASE_URL = "http://127.0.0.1:8000/v1"
$env:EAGLEHOUND_MODEL = "your-model"
$env:EAGLEHOUND_API_KEY = ""
uv run --frozen python -m eaglehound --desktop
```

不设置这三个变量也可以直接启动离线假身体工作台；配置齐全时，工作台自动使用真实 HTTP 会话。

默认使用普通 `POST /responses`。对支持 SSE 的网关，可使用 `--stream --stream-endpoint /responses`；兼容 Chat Completions 的网关可把 endpoint 改为 `/chat/completions`。流式适配器识别 Responses API 的 `response.output_text.delta` 事件和常见 Chat Completions chunk；身体工具通过 `eaglehound.agent_app.ToolDefinition` 接入，GUI 右侧工作区为实时画面预留。

打开终端输出的 `runs/<id>/index.html`，逐轮对照相机图、俯视轨迹、提示词、动作和反馈。默认任务是靠近桌下的红箱，脚本依次转向、平移两次并报告找到。预期共 4 轮，`success=true`、`initially_hidden=true`、`translated=true`。

## 接入多模态模型

选择支持 PNG 数据 URL 和非流式 `POST /responses` 的网关。设置服务根路径（如以 `/v1` 结尾）和模型名，认证信息仅通过当前进程环境变量提供。远端使用 HTTPS，本机回环地址也支持 HTTP。运行时会向配置的服务发送任务、相机图和公开状态。

以下为 PowerShell 示例，先将地址和模型名替换为实际配置。无认证的本机服务可跳过密钥输入。

```powershell
$env:EAGLEHOUND_BASE_URL = "http://127.0.0.1:8000/v1"
$env:EAGLEHOUND_MODEL = "your-vision-model"
$env:EAGLEHOUND_API_KEY = [System.Net.NetworkCredential]::new("", (Read-Host "API key" -AsSecureString)).Password
uv run --frozen --extra mujoco python -m eaglehound
```

- 不加 `--demo` 时真实调用所选服务，缺少配置会报错。默认使用 [标注任务](tasks/table.json) 和 [系统提示词](prompts/search.md)。
- 指定 `--task "找到蓝色的箱子"` 可自由输入任务，实验结果为 `success=null`。若要计分，用 `--task-file` 指定与场景匹配的标注文件。任务描述与目标实例的对应关系由实验者标注。
- `--max-turns 12 --seconds 180` 为默认预算。网络超时按剩余时间设置，返回后再次检查预算，过期决策不会执行。按 Ctrl+C 可终止。
- `run.json` 保存代码版本、场景配置、提示词与请求模型，`steps.jsonl` 保存实际图文请求中的文本、返回模型名、输出、动作和耗时。数字命名的 PNG 是请求原图，`private/` 存放评估数据，`result.json` 分开记录模型声明和独立得分。实验目录默认不提交到 Git。

## 对照实验：工作日志、观测间隔和可用传感器

默认每轮只要求一个动作 JSON，输入包含当前 RGB 和近 6 条动作或错误。以下三个开关相互独立。配置好上面的模型连接后，例如用同一任务比较无里程计条件下的两种回复格式：

```sh
uv run --frozen --extra mujoco python -m eaglehound --no-odometry
uv run --frozen --extra mujoco python -m eaglehound --no-odometry --journal
```

- `--journal` 使用[日志提示词](prompts/journal.md)。模型先写一行给下一轮看的观察和意图，再单独输出动作 JSON。下轮带上最近 12 条工作记录、航点请求和执行结果。没有合法动作就不移动。只保留公开记录，不请求内部推理过程。
- `--no-odometry` 关闭仿真提供给智能体的里程计和实测轨迹。模型仍可按当前机体坐标提交航点，收到执行状态、障碍反馈和新图。仿真评估器独立记录真实轨迹。
- 给上面两条命令分别追加 `--reobserve-m 0.75 --reobserve-deg 60` 即可做四组对照。MuJoCo 先验证整条轨迹，再在累计行程或累计绝对转角先达到阈值时停下，重新拍照和决策。剩余航点作废。两个阈值均可单独使用，默认都关闭。它们是本次仿真实验的采样参数，并非真机参数。

比较时保持任务、起点和预算一致，分开看首次入镜、重复视角、遇阻恢复、模型声明和独立判分。记录返回模型名和是否真的提前停下。只运行一次不能判断哪种设置更优。

### 视角记忆实验

`--spatial` 选用另一种工作日志（自动启用 `--journal` 的公开记录格式），同步和连续相机均可使用。它不规定先转向还是先平移，也不改变动作 JSON、控制器或评分。对照时保持传感器条件不变，只把 `--journal` 换成 `--spatial`：

```sh
uv run --frozen --extra mujoco python -m eaglehound --live --journal --no-odometry
uv run --frozen --extra mujoco python -m eaglehound --live --spatial --no-odometry
```

- 每条视角记录关联帧号、当时的观察笔记、相对该轮起点的航点意图、执行状态与可用实测值。例如「请求：向右0.5米，朝向不变。执行：遇阻。实测：向右0.1米，朝向不变。」未测量的结果不按请求值补齐。
- 有里程计时，程序将历史机位与朝向换算到**当前机体坐标**，并标记近期同朝向帧（角差四舍五入至 0.1°）。这只是显示约定，不是传感器精度。同向不代表看过同一个地方，机位也不是物体坐标。
- 不论有无里程计，若当前决策图与以前某张 PNG 字节完全一致，会指出最近一次匹配的帧号，并在最近 12 轮之外补回该条记录。相同图像不证明回到同一机位；没匹配也不表示区域没看过。此机制适合静态仿真，不能替代真实相机的视觉定位或建图。

## 连续相机与途中观察

先试离线回放，或自己用第一人称视角操作（窗口需有 Tk 支持）：

```sh
uv run --frozen --extra mujoco python -m eaglehound --demo --live --view
uv run --frozen --extra mujoco python -m eaglehound --manual --no-odometry
```

键盘模式下 W/S 前后、A/D 左右平移、Q/E 左右转，按住可连续运动；F 声明找到、X 声明失败。窗口中空格只暂停本段动作，Esc 结束本局。键盘默认最多 1000 段，仍受总时间限制。只需离线回放时可以不加 `--view`。

### Basalt 持久会话导航

本地已有 Basalt 流式网关或 SSH 隧道时，在项目根目录运行默认的 MuJoCo 桌下红箱任务。需要认证时，单独设置 `EAGLEHOUND_BASALT_API_KEY`，不会读取 HTTP 模型的密钥。

```powershell
uv run --frozen --extra realtime --extra mujoco python -m eaglehound --basalt-url ws://127.0.0.1:18093 --watch-after 0.16 --view
```

`--basalt-url` 自动启用 `--live`，根地址自动补齐 `/v1/stream/session`。去掉 `--view` 可无窗口运行。默认传最新两帧 RGB，只有一帧时传单帧，也可指定 `--images 1`。每次主决策只附带最近一轮公开反馈。标注、俯视图与距离和可见度测量留在本地判分。

同一连接在静止时接受 `trajectory` 或 `finish`，运动中只接受 `pause` 或 `continue`。去掉 `--watch-after` 即关闭途中观察。可加 `--no-odometry`、`--max-age` 或 `--task-file`，不能与独立观察模型、`--stream`、`--journal` 或 `--spatial` 混用。

### Responses 连续相机

配置好主模型后运行（不用额外的视频接口）：

```sh
uv run --frozen --extra mujoco python -m eaglehound --live --view --journal --no-odometry
```

- `--live` 按固定仿真步长执行有限轨迹，默认 `--fps 24 --speed 1`。第一人称窗口及记录在请求期间继续刷新；没有待执行动作时底盘静止。静态场景中相同位姿复用 RGB，**相机采样频率不是模型决策频率**。速度倍率改变仿真节奏，不缩放网络时间和整局秒数。
- 每轮主模型收到上一段运动的等间隔抽帧，默认最多 7 张，最后一张为当前帧。初始只有 1 张。可用 `--images 1` 对照单帧输入。仅支持单图的网关不要开启多图。主请求超出 `--max-age 30` 秒、等待时画面或状态变化，都不会执行其动作。
- 可选 `--watch-after 0.16`：运动中每隔至少 0.16 个仿真秒，取上次请求后的新画面（最多两张）做一次轻量观察。最多一条在途请求，不排队。观察员只能请求暂停并附带线索，不能移动、替主模型宣布成功或替代碰撞检查。动作先结束就取消请求，暂停后按真实停下的位置重新拍照。服务端可能仍然计费。
- 默认复用主模型。要换用独立的本地观察模型，先启动支持多图 Responses 的本地服务，再把下列示例中的地址、名称换成实际值。**独立地址不继承主密钥**；若需要认证只读 `EAGLEHOUND_WATCH_API_KEY`。只传 `--watch-model` 时使用主服务及其密钥。

```sh
uv run --frozen --extra mujoco python -m eaglehound --live --journal --no-odometry --watch-after 0.16 --watch-base-url http://127.0.0.1:18081/v1 --watch-model local-qwen3-vl-8b --speed 0.5
```

本例故意以半速运行，让观察员有更长的墙钟时间响应；不能与原速做直接性能比较。`index.html` 支持按真实时间回放、只看运动和拖动进度。逐轮可核对输入序列、动作、途中观察及丢弃原因。`frames.jsonl` 是相机时序，`camera/` 存原图，`steps.jsonl` 内的 `inputs` 和 `checks` 对应实际请求。普通图文请求并不意味着服务端能向正在解码的模型连续注入视频或复用视觉缓存。

## 开发与验证

```sh
uv run --frozen python -m pytest -m "not simulation" -q
uv run --frozen --extra mujoco python -m pytest -m simulation -q
```

首组无需图形环境。第二组包含真实 MuJoCo 渲染和本机 HTTP 回环测试，响应由测试脚本生成。两组都不依赖外部模型服务。

当前机器人为仿真全向底盘，使用运动学插值和 MuJoCo 接触检测。尚未接入真机、远程执行、MCP 或其他仿真器。扩展边界见 [架构与分工](docs/mvp.md)。
