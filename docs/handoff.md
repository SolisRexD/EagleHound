# 换机器继续 EagleHound 实验

## 1. 先验证本机仿真

需要 Git、uv 和可用的 OpenGL 环境。新机器首次拉取：

```sh
git clone git@github.com:SolisRexD/EagleHound.git
cd EagleHound
```

已有副本时，在干净的 `main` 上执行 `git pull --ff-only origin main`。随后在仓库根目录运行：

```sh
uv sync --frozen --extra mujoco --python 3.12
uv run --frozen --extra mujoco python -m eaglehound --demo --live --no-odometry
```

演示不调用模型。预期 4 轮、`success=true`、`initially_hidden=true`、`translated=true`。打开输出路径中的 `index.html` 查看回放。若无法创建 OpenGL 上下文，先检查这台机器的图形驱动和显示环境；不加 `--view` 也需要渲染。下面的独立诊断不需要 OpenGL。

## 2. 接模型，做成对实验

按 [README 的接入示例](../README.md#接入多模态模型) 在当前终端设置 `EAGLEHOUND_BASE_URL`、`EAGLEHOUND_MODEL`，需要认证时另设 `EAGLEHOUND_API_KEY`。服务须接收带 PNG 的非流式 Responses 请求，地址不要包含末尾的 `/responses`。密钥不要写入代码或提交到仓库。无需复制原机器的虚拟环境、权重路径或实验目录。

```sh
uv run --frozen --extra mujoco python -m eaglehound --live --no-odometry --journal --seconds 120
uv run --frozen --extra mujoco python -m eaglehound --live --no-odometry --spatial --seconds 120
```

默认每局最多 12 轮，单次决策最多 7 图。若网关只收单图，两条命令都追加 `--images 1`。再将两条命令中的 `--no-odometry` 同时去掉，可对照有里程计的条件。不要把传感器差异归因于提示词。

- `--journal` 是原工作日志。`--spatial` 将请求、执行状态、实测运动分开描述，关联历史帧和当时的公开笔记。有里程计时标注相对机位和同向帧；无里程计时不积分请求来猜测位姿。相同 PNG 只表示画面重复。两者都不规定搜索顺序。
- 看 `runs/<id>/index.html` 中每次实际输入和响应，尤其是中途见过但当前已消失的目标。核对 `run.json` 的配置、`steps.jsonl` 的返回模型名、`result.json` 的独立评分。服务可能路由，返回名也不保证标明底层权重。若要比较成功率，每种设置需重复多局。

## 3. 单独判断模型读不读得懂运动记录

不运行仿真，脚本直接使用同一套环境变量。第一条只生成题目，不发请求；第二条只发两次，去掉 `--limit 2` 才运行整组。

```sh
uv run --frozen --extra mujoco python .agent-workbench/tools/motion_probe.py --suite pose --dry-run
uv run --frozen --extra mujoco python .agent-workbench/tools/motion_probe.py --suite pose --limit 2
```

| `--suite` | 请求数 | 比较内容 |
| --- | ---: | --- |
| `letter` | 120 | 40 道动作题 × JSON、原日志、中文动作描述，回答选项字母 |
| `verbal` | 120 | 同题同选项顺序，改答选项原文 |
| `pose` | 32 | 16 道多步题 × 原日志、当前视角记忆，均给合成的理想里程计 |
| `first` | 9 | [固定首图](images/start.png)，三种问法 × 三种任务措辞，人工看公开回复，不自动评分 |

题目和选项顺序固定。前三组为纯文本输入，限 32 个输出 token；首图组限 100 个。服务需支持 `temperature=0` 和这些输出限制。错误会停止本次诊断，已完成的请求体、返回名、公开回复和判分保留在 `runs/probe-*/results.jsonl`，不含认证头。题目答案只在本地评分，不随请求发送。中文动作描述是单独的实验格式，不等同于完整的 `--spatial`。

## 4. 这轮发现与下一步（2026-12-16）

本机 llama.cpp，Qwen3-VL-8B-Instruct-abliterated Q4_K_M 配视觉投影。以下是特定量化版本和模板的小样本观察，不代表整个模型系列。

- **首轮没有运动历史。** 同一张图，只说找红箱时三次都答中央家具是柜子；任务加上“桌子下面”后三次都答桌子或工作台。可能存在任务文字对视觉判断的影响，不能把首轮平移直接归因于模型不懂 JSON。
- **读出动作与推算空间位置是两件事。** 单步指令题按 JSON、原日志、中文描述的顺序，答字母分别为 2/8、3/8、8/8，答原文为 5/8、4/8、8/8。仅换中文描述，转后平移题两种答法仍都是 0/8。
- **同样给理想里程计**，原日志与当前视角记忆相比，转后平移为 2/8 对 7/8，旧视角识别为 1/8 对 5/8。程序直接提供坐标换算与同向索引，不能据此声称模型自身空间推理变强。
- **真实模型驱动的 MuJoCo 搜索三局均未通过。** 无里程计一局第 7 轮误报；有里程计两局（加入同向索引前、后各一次）均耗尽 12 轮。这里没有同版本重复实验，不能推断导航成功率提升。

下一步先用目标模型跑 `first` 和 `pose`，再回到成对搜索实验，区分首图误认、运动理解错误和把途中旧图当成当前图。不要把“先环绕房间”或目标方位写进提示词。原始运行数据留在实验机器，本仓库提供可重跑的题目与当前实现，不复刻已淘汰的中间版本。
