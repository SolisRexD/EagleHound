# Minecraft 动作记忆：500 拍配对回放

## 固定对照

只比较动作驱逐。两组各自 START，按相同顺序跑完 500 拍后 END，同一引擎、双卡、单槽、INT8 KV、resident 1024、A2 224 行、3 Hz 顺序投帧、greedy、最多 96 个输出 token。每拍都保留最新视觉，先收动作再驱逐，收到 ACK 后才发下一帧。**不追加转折摘要、复核问题或换向指令**，不修改线上 profile。

| 顺序 | 输出 | 每拍命令 |
|---|---|---|
| 1 | `vision.jsonl` | `SESS_EVICT_VISION 32 1` |
| 2 | `linked.jsonl` | `SESS_EVICT_VISION 32 1 action_keep=6` |

`profiles/minecraft_nav/profile.toml` 提供控制标定，使用原 `manual.md` 与 `schema.json`；仅在回放中附加 `replay.json` 的 instruction。每拍用 plain 文字给出当前任务，段首标明新场景，不因切段清 KV。送模型的只有手册、约束、任务和当前图像；不传真人键鼠、时间戳、裁判标签、文件名或哈希。任务是看录像后指定的分段目标，不是 VPT 自带的逐拍语言标注。输出不会执行，更不代表闭环通关率。

**64K 与水位分开记录**：引擎上下文为 65,536 tokens。遵循 EagleHound 原生 64K 策略，默认水位 56,000；若指定水位本身就是 64 Ki，运行命令改为 `--watermark 65536`，两组必须相同，不能合并两种配置。用上一拍实回 pos 加 224、模板与目标 UTF-8 字节数、96 和 128 余量预检，触线时先 SOFT_RESET，再恢复目标。首次 START 的占位生成也先回到 root，不计为水位重置。检查重置首拍 reused=root、连续拍 reused=上拍 pos−1、序号和编码数、KV 位置、驱逐记账，以及抽样 GDN 指纹与范数。重置后动作与视觉计数重新开始；逻辑驱逐本身不回收物理 KV。两组生成长度可不同，触线拍不必相同。

## 输入与隔离

固定 5 条 VPT 原版 10.0 录像，每段取 100 拍，原生 640×360、20 Hz。每段零基拍 `k` 的观察帧为 `start + floor(20*k/3)`，真人真值取从该 tick 到下一拍之前的全部 6 或 7 条键鼠记录，末拍不补帧。CPU FFmpeg 按帧号选择、双三次放至 1024×576；PNG 无损封装，解码后核对 RGB24 SHA-256，再封装 BMP 送精确锁存。不是原生高清，也不是带反馈的实时控制。

| 拍号 | 源视频 SHA-256 前缀 | 起始 tick | 目标 |
|---|---|---:|---|
| 1–100 | dfc31d64c1f2 | 40 | 林地采集云杉原木 |
| 101–200 | 958be1c814af | 560 | 沿矿道向下采集石头和矿石 |
| 201–300 | 080382f31966 | 4140 | 从草原寻找石层并采集圆石 |
| 301–400 | 201614a8156b | 2800 | 穿过积水洞穴，避开岩浆 |
| 401–500 | f2c6c5342773 | 74 | 在岩浆洞穴寻找安全岩台路线 |

打包前锁定 FlowTrainer `eval_suite.json` 和 `eval_suite_v2.json` 的文件摘要，核对两版全部 82 个排除哈希一致。按视频和动作文件双 SHA-256 排除整源，并排除旧长跑和额外禁用来源；要求扩容验收清单与来源账本相符，回读双文件，验证连续 tick、N+1 帧、非 GUI 和 Pilot v2 窗口不重叠。**这五条录像与 Pilot v2 存在同源关系**，避开其采样与监督窗口，不宣称是训练整源留出集。仅用于获准的内部回放，不公开上传或加入 Git。

`mc28.pyz` 为一个可执行 ZIP：包含工具、profile、`frames/`、双文件摘要和清单指纹 `provenance.json`、逐帧序号/哈希及真人按键、鼠标按钮、位移、滚轮 `human.json`。不含原片、模型、二进制或依赖包。当前上传件 SHA-256：`a4f1ad27f70a0c4463130b09fa7927aa6c1c1d98c0fb1b2619d92ebfd806fc13`。不同 FFmpeg、Pillow 或工作树换行可能导致重新打包的摘要改变；复核以实际传输件和逐帧摘要为准。

## 运行

Windows，在 `E:\EagleHound` 下用 Python 3.12、Pillow、CPU FFmpeg。已有包可直接执行后两行。重建时输出文件必须不存在，可把 `$dir` 改为新目录。Basalt 源码需包含 `tests/program/anti_collapse_test.py`、`streaming_memory_test.py`、`sess_stream_test.py` 与 `serve.engine.process_sess`，使用其 Python 环境，不向参考仓写缓存。

```powershell
$dir = '.agent-workbench\verification\mc28'
.\.venv\Scripts\python.exe -X utf8 -B .agent-workbench\tools\mc_replay_eval.py prepare --data E:\Data --benchmarks E:\FlowTrainer\benchmarks --out $dir
Get-FileHash "$dir\mc28.pyz" -Algorithm SHA256
E:\basalt\.venv\Scripts\python.exe -B -X utf8 "$dir\mc28.pyz" check --basalt E:\basalt
```

`check` 只读，不加载模型或访问 GPU。核验包内全部 RGB、时间对齐、手册示例、错误输出拒绝、转向阈值与优先级、全停和理想预测计分。当前包应为 500 个不同 RGB、3,330 条真人 tick、17 个突变窗和 145 个静稳窗；真人主类为前进 85、停步 15、左转 123、右转 110、采掘 163、其他 4。这些是输入统计，不是模型成绩。

Linux，仅由主代理在授权、核卡并确认两卡可用后执行。将单个 `mc28.pyz` 放到 Basalt 根目录的上一级，进入 Basalt 根目录，使用该仓环境的 Python 3.12。`PACK` 指向现有只读模型包，`MAIN_UUID`、`VISION_UUID` 为已核实的完整 GPU UUID，顺序对应逻辑卡 0、1；输出目录必须未存在。

```sh
set -eu
BUNDLE=../mc28.pyz
OUT=../mc28-results
echo "a4f1ad27f70a0c4463130b09fa7927aa6c1c1d98c0fb1b2619d92ebfd806fc13  $BUNDLE" | sha256sum -c -
python -B "$BUNDLE" check --basalt .
: "${PACK:?}" "${MAIN_UUID:?}" "${VISION_UUID:?}"
CUDA_VISIBLE_DEVICES="$MAIN_UUID,$VISION_UUID" python -B "$BUNDLE" run --basalt . \
  --engine bin/basalt --model "$PACK" --out "$OUT" --watermark 56000
python -B "$BUNDLE" score --basalt . --out "$OUT"
```

`run` 生成 `run.json`、`engine.log`、两个 JSONL 和 `summary.json`。逐拍保存响应原文、规范动作、人工与预测主方向、序号、历史行数、时延、驱逐回执和抽样显存。只有两组均完整且通过审计才出汇总。`score` 不启动引擎，重新核对包指纹、两组每拍的序号、真值和帧摘要，从响应原文重新评分，向标准输出打印 JSON。Windows 可用同一份包和只读 Basalt Python 环境离线复算。

## 计分约定

- `effective`：每组分母固定 500。`move` 是方向平移或跳跃；`camera` 是相对位移按 profile 屏宽高标定、或扫描速率按 1/3 秒换算后任一轴绝对值 ≥16 counts；`interact` 是左右键交互、切槽或背包。松键、空动作、只改 step/view 不算。三项可重合，`any` 取并集。“有效”只指非空控制信号，不保证操作成功。
- `longest`：连续相同的规范控制拍数，按 hold、跳跃、两轴过阈值后的符号和交互计；忽略 JSON 排版、意图措辞、view 与同向幅度抖动。全程连续计算，另列 `per_100`。
- `cuts` / `quiet`：沿用上轮每 16 像素采样 RGB，相邻帧平均绝对差 ≥32/255 为突变。相对前一拍，在突变当拍至后两拍任一控制变化算响应；静稳要求连续三拍均低于阈值，窗口互不重叠。`scene_switches` 单列第 101、201、301、401 拍开始的四个切段窗，伴随目标变化，不等同纯视觉响应。
- `direction`：真人左键严格过半为采掘代理，否则净水平鼠标位移绝对值 ≥16 为左右转（右正），再判 W 严格过半为前进；仅 A/S/D 主导记 other，其余为水平停步。模型按相同顺序取 mb=L、水平转向、fwd、其他平移、停步。左键不等于确实挖到矿；垂直看向、跳跃和右键另在有效动作中统计。`rate` 为五类命中/496，模型输出 other 不算对；`all_turns` 为同一命中数/500。另报逐类分母、宏召回与真人行×预测列混淆矩阵。
- `pp`、`dec`、`wall`、`evict_ms` 为毫秒 P50/P95。wall 从本拍预检睡眠后至解码返回，含必要重置，不含封图、后置驱逐和诊断。两组比较输入 RGB，而非保证 A2 历史逐位相同；保留 `missing_history`、`resets`、`actions_evicted`、`action_blocks_peak` 和 `offloaded` 供解释。

## 双卡实测结果（2026-12-21）

物理 GPU 5/4，450 W/卡，Basalt NVFP4 + INT8 KV，A2 224 行，未启用路线 B 压缩器。两组均以 `minecraft_nav` 在 64K 上下文、56,000 token 水位、3 Hz 写入下回放相同的 5 段 VPT 10.0、500 张不同 RGB、3,330 条真人 tick。不执行键鼠。两组均完整返回 500/500 个合法响应，并从原文复算。

| 指标 | 仅驱逐视觉 | 联动驱逐，action_keep=6 |
|---|---:|---:|
| 移动 | 92/500 (18.4%) | 112/500 (22.4%) |
| 视角 | 22/500 (4.4%) | 108/500 (21.6%) |
| 交互 | 88/500 (17.6%) | 47/500 (9.4%) |
| 非空并集 | 193/500 (38.6%) | 210/500 (42.0%) |
| 众数（空控制） | 61.4% | 58.0% |
| 规范动作熵（bit） | 1.7241 | 2.1485 |
| 全程最长相同动作（拍） | 84 | 90 |
| 每百拍内最长连击 | 50 / 38 / 20 / 57 / 84 | 29 / 51 / 33 / 74 / 41 |
| 每百拍众数占比（%） | 56 / 80 / 55 / 86 / 95 | 35 / 57 / 33 / 93 / 79 |
| 突变响应 | 6/17 (35.29%) | 7/17 (41.18%) |
| 静稳变化 | 32/145 (22.07%) | 20/145 (13.79%) |
| 切段响应 | 3/4 | 3/4 |
| 真人主方向命中（排除 4 个 other） | 121/496 (24.40%) | 103/496 (20.77%) |
| 以全部 500 拍为分母 | 24.2% | 20.6% |
| 五类宏召回 | 32.54% | 34.01% |

| 真人类别 | 仅驱逐视觉命中 | 联动驱逐命中 |
|---|---:|---:|
| 前进 | 26/85 | 34/85 |
| 停步 | 12/15 | 14/15 |
| 左转 | 3/123 | 9/123 |
| 右转 | 2/110 | 4/110 |
| 采掘代理 | 78/163 | 42/163 |

**联动驱逐提高了动作多样性，没有提高真人一致率，也未根治复读。** 四个非采掘类别合计多命中 18 拍，但采掘少命中 36 拍，其中被判成停步的采掘拍从 82 增至 117。两组微平均均低于恒猜采掘的 163/496（32.86%）。联动组的 90 拍连击跨百拍边界。两组均未响应第三次切段；突变仅 17 个窗口，多响应 1 个不足以证明稳定改善。离线录像不会随模型动作变化，不能外推实际游戏闭环成功率。

| 运行证据 | 仅驱逐视觉 | 联动驱逐 |
|---|---:|---:|
| 重置拍号 | 186、367 | 185、366 |
| KV 峰值（token） | 55,474 | 55,656 |
| 视觉驱逐 / 动作驱逐 | 404 / 0 | 404 / 482 |
| 动作死块峰值 / offloaded | 0 / 0 | 2,064 / 0 |
| 非首帧缺满 48 行历史的拍数 | 13 | 9 |
| pp P50/P95（ms） | 61.8 / 69.3 | 61.2 / 68.2 |
| dec P50/P95（ms） | 38.3 / 50.2 | 38.5 / 48.2 |
| wall P50/P95（ms） | 150.47 / 170.71 | 149.45 / 168.63 |

两组输入帧顺序和内容一致，但异步历史缺行和重置位置不同，不把全部差异归因于动作驱逐。实验后物理 GPU 4/5 各回到 2 MiB，无计算进程；管理端各 496 MiB 为监管口径。

### 证据指纹（SHA-256）

- 引擎：`9df76642f3fa59613a2b42412e98755438b0d73161c18a694e6eea8809bb567e`。
- RGB 序列：`862c13ffd0c50f03d8e2778f2a22f4feafe7d462985deeef5b237c42f783531e`。
- `.agent-workbench/verification/mc28/mc28-evidence.tgz`：`fa689530b3bafba9ff6fa878beedf17939e8f9afa07ab2866744f33dbd8579b6`。
- `.agent-workbench/verification/mc28/mc28-results/summary.json`（含逐类混淆矩阵）：`ae5cdc5ca888ed01c6956348078ec10d0bc571bb14540853d593f6a3a8854c5c`。
