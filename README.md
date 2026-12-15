# EagleHound · 鹰犬

左牵黄，右擎苍。

Different Bodies. One Mind.

EagleHound 是面向具身智能研究的运行框架。第一版围绕自然语言目标搜索，用第一人称图像、身体能力和运动反馈驱动多轮决策。当前提供 MuJoCo 室内场景、同步 Harness、兼容 Responses 的图文接口与独立判分。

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

## 开发与验证

```sh
uv run --frozen python -m pytest -m "not simulation" -q
uv run --frozen --extra mujoco python -m pytest -m simulation -q
```

首组无需图形环境。第二组包含真实 MuJoCo 渲染和本机 HTTP 回环测试，响应由测试脚本生成。两组都不依赖外部模型服务。

当前机器人为仿真全向底盘，使用运动学插值和 MuJoCo 接触检测。尚未接入真机、远程执行、MCP 或其他仿真器。扩展边界见 [架构与分工](docs/mvp.md)。
