# EagleHound 工程状态（2026-12-26）

## Route B 236 行协同验收

**不放行。** 见 `docs/basalt2flow/benchmarks/route_b_trifecta_final.md`。run34b 独立 best@240 运动 123/128、128/128、15/16，采矿 59/64、14/16，GUI 命中 54/64、中位 0.01235，但 P95 0.27998、离群 4。未导出或上线 run34b。仅以旧 run34a 做工程核验，五组最低逐行余弦 0.999997064965，memcheck 0 errors。旧权重 NVFP4 实机 480/480 stop，v2 114/128、99/128、8/16、55/64、13/16，GUI 51/64。双卡 236vt 中位源到决策 172.594 ms，19.024 包/s、12.086 决策/s，B1/B2 各自 45 次动作单一。原始证据、逐题评分与双卡回执位于 `.agent-workbench/verification/route34/`。16:38:19 香港时间 GPU 6/7 均 496 MiB、0%、零进程，临时模型映像已关闭。

- 上轮收口仅本地提交 EagleHound `5c45914`、FlowTrainer `ed8c0fe`。Basalt 基于 `89d2ad3`，FlowDataKit 基于 `79c47b3`。本轮开发留在工作树。
- 客户端按 `vision_b236` 协商。显式请求 b、无压缩器声明时使用 A2，拒绝旧 B160。默认 off。见 `docs/basalt2flow/RUNBOOK.md` 第 7 节。非仿真 148 通过、17 排除，干净 MSVC 17/17、原生核心及 20 项 WS 通过。四份回环回执在 `.agent-workbench/verification/track3_smoke`。另在 CPU 上以构造的 SESS 回执连接真实 Basalt StreamSession 和 EagleHound VisionWindow，验证 B236、双卡与单卡 A2 以及 B160 拒绝。
- Phase 5 设计见 `docs/basalt2flow/PHASE5_ACTION_AND_SCALE_DESIGN.md`。字幕包 `E:\Data\manifests\web_subtitled_stream_v1` 已有 2,062 段、7,876 条安全字幕、6,925 训练窗及 946 开发窗。无需重包。
- 只允许阶段 A 交还双卡后进入阶段 B。A 的状态和本地离线盲评在 FlowTrainer `.agent-workbench/verification/run34b/`。B 仅使用已核验的 `FLOWB002`，旧权重仅作工程验证。远端 `/root/basalt2flow/route34/bench` 与本地 `.agent-workbench/tools/route34_bench.py` 复用上轮投递与评分工具，顺序 S1/A1/B1/B2/A2/S2。已核对冻结三指纹、256 张 RGB、480 条 token 模板。用卡前后须重新核对工作台、UUID/PCI 与进程。

## 路线 B 同图反序反号

- 上轮收口 EagleHound `87e1042`、FlowTrainer `17dfedf`。见 `docs/basalt2flow/benchmarks/route_b_sign_breakthrough.md`。冻结 W8A16；150 个去泄漏录像源、1,200 对均衡 200 ms 真值，从 run31f 续训 888 步。正反位移同批、只用正向真人转向，完整四轮换和轴内反号 margin。终点 run32f，证据在 FlowTrainer 的 `.agent-workbench/verification/sign32/`，不入库。
- 单次终点盲测：v2 位移 126/128、转向 125/128，轴均 128/128，轴内符号 98.44% / 97.66%；全轮换 30/32、31/32，位移双向全轮换 15/16。采矿 53/64、双向全轮换 12/16。GUI 52/64、中位 .01413、P95 .35616、5 个图标偏差 >.25。仅方向过线，整体不放行、不扩参、不部署。独立 GUI 对照零历史尾部变短但命中下降，不能单独归因历史内容或位置。下一轮以独立图标及采矿录像做生成式双验收，禁用冻结题挑模型。
- 数据根 `E:/Data` 总预算十进制 1 TB。VPT 增补验收 140 对，已锁定训练面板不追补；新 OS-Atlas 桌面集去重留 39,680 张、945,375 框，未用于 run32f。只取 `manifests/atlas32.*.jsonl` 和 `web_subtitled/eligible.json` 指定样本，以 `manifests/catalog.json`、`web_subtitled/quality.json` 的审计口径为准。GPU 任务均退出，未改引擎、内核或原权重。

## 路线 B 200 ms 联合监督

- 上轮收口 EagleHound `c490c07`、FlowTrainer `06b8b70`。见 `docs/basalt2flow/benchmarks/route_b_direction_200ms.md`。真实四 tick 留出新旧输入方向均 53/55；旧输入两路已有等 L2 能量。W8A16 全冻结 640 步末 64 运动批位移/转向 CE 0.915/0.883，未触发 LoRA。终点 `run31f`，证据在 FlowTrainer 的 `.agent-workbench/verification/direction31/`，不入库。
- v2 位移 51/128、转向 58/128，全轮换 3/32、6/32；位移双向全轮换仍 0/16。采矿 57/64、双向全轮换 14/16。GUI 56/64、中位 .01120、P95 .22484，仍有 3 个 macOS 图标大偏差；门控未学会明显静默。不放行、不部署。下一步优先拆出同轴正负号错误及独立 GUI 图标集上的历史位置/内容影响。

## 路线 B 信息流与穿透体检收口

- FlowTrainer `06b8b70`，见 `docs/basalt2flow/benchmarks/route_b_infoflow.md`。500 ms 相关探针位移 87/96；冻结主干体检第 64 步两项 32/32。300 步后采矿顺序 v2 48/64、双向全轮换 8/16；位移/转向全轮换仅 4/32、2/32。GUI 52/64，但 P95 .58367，8 个大偏差。未部署。
- 下一步排除原 75 个探针留出源，重算 200 ms 成对光流和鼠标真值，检查等能量投影、历史静默和裸 A5 分布锚定。保留冻结资产与原始权重。

## 路线 B 空间与训练消融收口

- FlowTrainer `3afa005`，引擎不变。详见 `docs/basalt2flow/benchmarks/route_b_ablation.md`。A5 原生 20×11 双帧 52/64；有界残差 B 在 500 步时 51/64，空间余弦约 0.9991。方向、时序全轮换仍未突破，不能据此认定 LoRA 必需或无效。
- 下一步仅在独立训练来源上定位原生特征、历史桶、冻结主干三个环节，先通过小样本穿透体检再放行泛化训练与盲测。不改引擎，不扩大训练规模。

## 路线 B 首轮试训、部署与同域回放收口

- Basalt `89d2ad3`（`68de86b..89d2ad3`，14 份补丁），FlowTrainer `7d80c52`，Minecraft 回放 `5b389a7`。本地提交，不推送。
- 见 `docs/basalt2flow/benchmarks/{route_b_pilot_results,route_b_deploy,mc_memory_replay}.md`。首轮 1,000 步，最低验证损失在第 600 步；空间残差偏离导致质量闸未通过。首版权重仅供诊断，不入库，不替代 A2。双卡插件逐行余弦 > 0.99999，部署 GUI 2/64，速度不能代替精度验收。MC 联动驱逐增加多样性，但真人方向一致率 24.40% → 20.77%。
- 后续仅在 FlowTrainer 做零训练空间归因、有界残差与轻量 LoRA 对照，保留冻结测试资产，选模使用独立源。

## 已验收：联动驱逐、双卡常驻底座与扩容

- Basalt `0a57aeb`，补丁栈 `68de86b..0a57aeb` 共 13 份；客户端 `b3257a4`；FlowTrainer `ba03147`、`8206ec5`。均仅本地提交。
- 证据见 `benchmarks/{anti_collapse_memory,backbone_alignment,route_b_pilot_v2}.md`。3,723 窗已提取，尚未试训。动作联动驱逐需用同域 MC 回放验证，不能将跨域多样性等同动作正确率。
- 用户批准常驻 W8A16 用于冻结反传：HF 适配零误差、M-RoPE/PLE 检查、与 FP16 KV 同量级、ScreenSpot 至少 53/64 且中位误差容差 0.002。此决定取代上轮旧闸，保留旧报告。最终以真实 Basalt NVFP4 + INT8 KV 的冻结 v1/v2 成绩为准。

## 已验收：时序诊断、流式记忆与路线 B 试训前置

- Basalt `d34c8dd`，补丁栈 `68de86b..d34c8dd` 共 12 份；FlowTrainer `1ee7521`（v2 轮换评测）和 `fd86e02`（特征、模型与反传）；FlowDataKit `79c47b3`。均未推送。
- 见 `docs/basalt2flow/benchmarks/` 下的 `streaming_memory.md`、`temporal_diagnosis.md`、`route_b_pilot.md`。2,000 轮 GDN 未出现数值发散，但最长 637 次重复动作。视觉块仅逻辑驱逐，不回收物理页。双帧合并与无图对照同为 96/320，不能将其字母预测当作真值。
- 49,998,848 参数压缩器尚未执行优化器步骤。已验证原生特征和冻结输入梯度，但首词固定的 Top-1 不构成对齐证据。下一步：内容探针、逐层与 GUI 校验、常驻反传测速和超龄动作驱逐对照。任何训练窗口必须与冻结题源及衍生物隔离。

## 已验收基线：双卡视觉、训练数据与冻结基准

- Basalt 双卡收口点 `083c41a`，补丁栈 `68de86b..083c41a` 共 11 份，未推送。FlowTrainer 为独立 uv/Git 工程，冻结 `benchmarks/eval_suite.json` 与 `benchmarks/baseline_eval.json`，不得用评测录像及其衍生数据训练。
- 双卡隔离目录 `/root/basalt2flow/hetero`。见 `docs/basalt2flow/benchmarks/dual_gpu_vision.md` 及未入库的 `verification/hc-evidence.tar.gz`、`verification/hc-long2.tar.gz`。1024 档 23.93 个视觉包/s，14.00 决策/s；720p 档未达 24 Hz。限速 3 Hz 测 32K 连续约 40 s，不代表已验证 60 s。服务、隧道及临时映像均已关闭。
- 下一轮先审 `docs/basalt2flow/ROUTE_B_COMPRESSOR_DESIGN.md`：16 个时序摘要 + 16×9 网格，64–128 无坐标 latent 仅作消融；记忆改造先按 KV 水位，后做 GDN/QSA 分离与长跑。原生方向/时间有明显选项偏置，不可直接蒸馏字母结果。
- 数据以 `E:\Data\manifests\catalog.json`、`E:\Data\web_clean\dataset_stats.json` 和 `report.html` 为准。训练排除冻结题源及副本（含 clip_001/006）；重标以 `quality_review.json` 区分证据，非动作真值。源许可须单独复核，未启动训练。

## 已提交基线：双流与路线 A 收口

- EagleHound `5200f47`（录制器和 FlowEpisode v1）、`a389edd`（路线 A）；Basalt `ae9e56a`，均在 `basalt2flow`。补丁栈 `68de86b..ae9e56a` 共 10 份。独立 FlowDataKit `1c62e9d` 包含清洗、事后重标和 33 项测试。
- 详见 `docs/basalt2flow/benchmarks/{dualstream,route_a_fusion}.md`。单卡 A2 高清生产者接近 24 Hz，但 pp 从 55.9 升至 97.0 ms；不能将编码吞吐视为决策频率或时序理解质量。
- lab-09 不使用浏览器；每次核对低显存、UUID 和进程，不假定固定卡空闲。新一轮 B/D 共用单卡，C 独占双卡实验窗口，不交叉。既有隔离构建目录 `/root/basalt2flow/dualstream`，原 `/root/basalt` 未覆盖。上一轮服务、临时隧道和内存映像已释放。
- 当前短动作按上轮 prefill 中点调度；吞吐提升不等于画面更新鲜。MuJoCo 真模型已能识别目标，但距离误判，私有判分未通过。后续关注实际画面年龄和距离校准，勿把脚本回放当真模型成绩。

## 历史记录（从 2026-12-18 起）

MiniCPM 路线已到应用层边界，转入 basalt + Qwen4-35B-A3B 改造路线。
方案见 docs/engine-modification-plan.md（含源码级调研结论与 M1a/M1b 拆分）。

## 远端（ssh -p 22009 root@10.13.0.9，lab-09-dyy）

- basalt 源码：/root/basalt（HEAD 68de86b，v0.8.0 之后），源码构建完成：
  bin/basalt、basalt-bench、basalt-vision、basalt-device；doctor 全绿
  （驱动 590.48.01/CUDA 13.1，cuBLAS 13.1，8x RTX 5090 32GB，RAM 1007GiB）。
  构建命令：CUDACXX=/usr/local/cuda/bin/nvcc cmake --workflow --preset release。
  注意：不要设 UV_DEFAULT_INDEX 镜像，uv.lock 锁定 pypi.org 源会导致 --locked 失败。
- 权重下载中：/root/models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt（34.4GB，
  ModelScope jesdga/Qwen4-35B-A3B-Basalt，~50-100MB/s），日志 /root/eaglehound/logs/nvfp4_download.log。
- 发布版二进制备份（冻结基线，供 parity 对照）：/root/basalt-bin/basalt-v0.8.0-linux-x64.tar.gz
  经 gh-proxy.com 镜像下载，日志 basalt_bin_download.log。
- 我们的旧服务已全部停止，GPU1/GPU5 回到基线；MiniCPM 权重与配置备份仍在磁盘
  （见 REMOTE_STATE_20261218.md）。
- M0 启动命令（权重就绪后，按 lab 规则申请单卡，先复核空闲）：
  cd /root/basalt && bin/basalt serve /root/models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt
  --gpu 5 --kv int8 --max-context 262144 --ple-io ram --vision dynamic --media-cache --port 8093
  本地隧道：ssh -p 22009 -L 18093:127.0.0.1:8093 root@10.13.0.9 -N

## M0 实测结果（2026-12-18 15:05，GPU5，basalt serve 8093，隧道 18093）

服务已于 15:20 左右停止（用户指示短期不改引擎，释放显存），GPU5 回到 501MiB 基线，
本地 18093 隧道已关闭。重启命令：
cd /root/basalt && bin/basalt serve /root/models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt
--gpu 5 --kv int8 --max-context 262144 --ple-io ram --vision dynamic --media-cache --port 8093
（启动前按 lab 规则复核 GPU5 空闲；加载 41.7GiB 约 332s；显存 21.9GiB；DFlash2 默认启用。）

探针 basalt_action_probe.py（真实桌面帧，无按键注入，session_id 续话 + json_schema + effort=off）：

| 帧尺寸 | ACTION 合规 | p50 | p95 | 持续速率 | 解码 | KV 缓存命中 |
|---|---|---|---|---|---|---|
| 768px | 10/10 | 329ms | 390ms | 2.9Hz | 1160t/s acc=100% | 91% |
| 448px | 10/10 | 250ms | 296ms | 3.8Hz | 1140t/s acc=100% | 92% |

每请求分解（448px 稳态）：视觉编码 media_ms≈87ms + 增量 prefill≈100ms（含检查点恢复，
新增仅 ~132 token）+ 解码 27token≈24ms + 上传/解析≈40ms。
结论：解码速度达标（1080t/s 量级验证）；瓶颈是每请求的媒体编码与检查点恢复开销。
下一步：①编码与解码流水线化（count_tokens 预热或 sidecar 并行）②M1b 引擎内帧 append
省去请求边界。历史图像需原样重发才能命中 PMATCH（占位文本会破坏前缀，已验证）。

## 本地

- basalt 源码副本：E:\basalt（与远端同 HEAD，含 .git，供调研与 fork 开发）。
- M0/M1a 探针：.agent-workbench/tools/basalt_action_probe.py
  （真实屏幕帧 -> OpenAI API + session_id + reasoning_effort=off + json_schema，
  测 TTFT/总延迟/ACTION 合规率，不注入按键）。
- 仓库改动全部未提交，保留给用户审核。
- 用户研究副本：E:\Basalt2Flow\basalt（源码）；E:\Basalt2Flow\models（NVFP4 权重 + README +
  configuration.json）。完整性已验证：34,384,266,513 字节，两端 SHA256 一致
  09bc931b1a7b8e2544fcc2b9d8c567f72e778fd4b4cbad0d7c21f7a74e3d07c0。

## Phase 0 完成（2026-12-18 晚，basalt2flow 分支零侵入）

- E:\basalt 分支 basalt2flow @68de86b，git 干净；容器 /root/basalt 同修订，
  单模型编译 build-qwen4（-DBASALT_MODELS=qwen4exp）成功，doctor 全绿。
- 基线报告：E:\Basalt2Flow\bench\results\baseline.md / baseline.json
  （容器副本 /root/basalt2flow/results/）。脚本 E:\Basalt2Flow\bench\bench_stream_baseline.py
  （calibrate/capture/run 三模式；capture 含光标 GDI 采集，run 纯标准库）。
- 核心数据（50 帧×3 档，剔除前 3 帧 warmup，450W，GPU5 UUID a2f81331）：
  68/122/254 tokens 档总闭环 P50 = 226/343/504ms；media_ms P50 = 78/87/100ms；
  prefill ~0.1s；解码 1200-1345 tok/s，DFlash2 接受率 100%；JSON 合规 150/150；
  reused 命中率 99.5-99.97%，零缓存失配重算。
- 已验证瓶颈：历史累积漂移（tier128 帧2-5 221ms → 帧45-50 426ms）；
  每帧视觉借还编码 ~80-100ms；偶发 P99 尖峰（疑专家换出）。
- 测量坑（已修复/已标注）：GDI BitBlt 不含光标→帧相同→缓存假命中（改 DrawIconEx）；
  光标轨迹周期 25 帧→后半程重复（tier64 后段漂移数据失真，已标注）；
  服务端日志 end= 前双空格（正则已修）；INFO media_cache 不落日志（新帧双发探针验证 109→0.8ms）。
- 服务已停止，GPU5 释放（496MiB），隧道已关。Phase 1 需重新申请卡。

## 关键源码结论（basalt）

- held prompt（PROMPT/BGEN #handle）可在解码期间并行 tokenize 新输入；
  ENCM 图像嵌入句柄（--media-cache）编码一次复用；PMATCH/检查点支持后缀增量续读；
  session_id 钉住槽位对话；/v1/answer_now 打断思考；BYIELD/STOP 抢占。
- M1a 先用这些原语做每决策一请求的增量帧循环（零 C++ 改动），实测后再决定 M1b。
- 协议总览：serve/engine/process.py 头部注释；架构：docs/architecture/continuous.md、serving.md。

## Phase 1 实施状态（2026-12-19 凌晨，--vision resident）

- E:\basalt 分支 basalt2flow：17 文件 +116/-40（引擎 C++ 7 + serve Python 4 + flags.toml +
  生成产物 + 测试）。红线目录（kernels/prefill）零触碰。
- 新增：引擎 --vision-resident N（i64，qwen4exp）；server --vision resident +
  --vision-resident-tokens（默认 1024）。常驻 arena 在 cache_size 前分配（load/vision.cpp），
  vis_attach 常驻分支保留 OnDevice(0)，vis_detach 常驻 no-op，encode_image fit_size 钳制 +
  encode_patches 入口 tokens<=cap 硬校验，cache_size 仅在 resident>0 时做专家全驻硬校验。
- 验证：gen.py --check 通过（Windows gen.py 写 CRLF 会破坏哈希校验，须在 Linux 重生成）；
  容器 serve/tests 全套 2492 passed 0 failed；本地定向 82 passed；test_request_shapes 断言已更新。
  split_vision_test.py 需双卡未跑（lab 单卡规则），dynamic 回归由 ABBA 的 D 轮覆盖。
- ABBA 实测：/root/basalt2flow/abba_phase1.py（D1→R1→R2→D2，GPU1 UUID 872dc5da，450W；
  GPU5 被 lab-05-mxk 占用故换卡），日志 /root/eaglehound/logs/abba_p1.log，
  汇总 aggregate_phase1.py → results/phase1_comparison.md。
- 基准脚本已修：光标周期=帧数+半径漂移+sha256 唯一性断言；新增 greedy/compare_greedy（token 级 parity）。
- ABBA 完成（D1 R1 R2 D2，GPU1 450W）：media_ms P50 80/87/99 → 9.1/15.9/26.7ms（6-9x）；
  总闭环 P50 232/305/360 → 161/236/288ms；解码与 acc 两模式完全一致；四轮专家均 100% 驻留
  10240 槽；resident 显存 +1068MiB（=1.04GiB 设计值）；greedy 逐 token 一致（189 tokens x 2 对）。
  报告 E:\Basalt2Flow\bench\results\phase1_comparison.md。GPU 已释放。
- 实施中修复：qwen4exp pack 的 dialect 不走 in_engine_vision 分支，resident 须在 modelfile 通用
  fallback 路径支持（与 dynamic 同路）；Windows gen.py CRLF 问题见上。
- 遗留：历史累积漂移仍在（tier256 182→354ms，Phase 2 目标）；R2 帧49 一次编码抖动 453ms；
  split_vision_test 需双卡待批。
- Phase 1 已提交：E:\basalt basalt2flow 分支 85435e9（18 文件，工作区干净）。
  Phase 2 设计调研进行中（SESS_* 协议：传输选型/状态不变量/控制与压缩三路）。
- Phase 2 实施（2026-12-19 凌晨）：SESS_START/FRAME/STEP/USER/COMPACT/INTERRUPT/END 引擎命令
  （方案 B read_exact 二进制帧；RGB 经 bottom-up BMP 包装走 stb——stb info 拒绝负高度顶向下 BMP；
  grammar 预编译 begin_with + sess 缓存；sess_append 锚点抑制仅留 root；COMPACT 复用 restore 最长前缀；
  定向 sess_stop 原子标志窗口边界刹停）。改动：state.hpp/protocol.cpp/request_parse/request_prefill/
  request_finish/decode_loop/session_request_read/session_request/session_runtime/request.hpp/
  commands/session_engine/guard.hpp/guard.cpp + serve/engine/process_sess.py + 测试。
- sess_stream_test 全过：root=79，帧追加 pos 162→258，COMPACT 回卷 79+摘要，中断刹停 5.5ms，
  中断后 grammar 干净（合法 JSON），SESS_END 后 GEN 回归正常。
- 500 帧 soak（三档×500，每 80 帧 COMPACT，250 帧处中断探针）运行中；serve 全套回归运行中；
  grammar_engine_test + conversation_restore_test 在 GPU2 回归。
- Phase 2 完成并提交 c3bd274（19 文件）。验收数据：
- Phase 3 完成（2026-12-19 下午）：basalt WS 网关（serve/ws.py stdlib RFC6455 + serve/stream.py 双线程
  StreamSession + handler /v1/stream/session 鉴权接入）+ SessClient 每会话队列路由 + effort_end 尾部渲染
  + 助手 turn 管理 + keep_stop 中断语义；EagleHound BasaltFlowSession/ObserverBody/VideoCapturer/GUI 观察模式
  （McClintock 代理实现，85 passed 零回归）。
  E2E 220 帧真实屏幕流：p50=94ms p95=125ms（含 WS 网络+采集），enc 10.5ms pp 46ms；
  2 次自动 compact（80/160）；插话中断 finish=cancel 93ms，重答准确（"Cursor moves slightly within the dark chat panel..."）。
  画面理解样本准确（四足机器人/计时器/IDE+3D 场景，逐帧变化检测）。
  联调修复链：PT/PP 进度行跳过、START 的 T 行、root 需 user turn 边界、每会话队列防僵尸偷行、
  stop-id 后读完 SESS_DONE、ERR 路由进会话队列、REASONING_INSTRUCTIONS 类属性、@seq 偏移解析、
  effort 尾部/助手头追加的 keep_stop 中断保持。
  basalt 最终全套见 p3_final_suite.log；Phase 3 提交待最终全套确认后执行。
  sess_stream_test 全过（中断 5.5ms、COMPACT 回卷、grammar 重置、GEN 回归）；
  serve 套件 2496 passed（heartbeat flaky 重跑 9/9 过）；grammar_engine_test ok、
  conversation_restore_test PASS（125/126 复用）。
  soak 1500 帧零错误：引擎侧 p50 66.3/77.9/100.9ms（68/122/254 档），enc 6.2/9.4/17.3ms，
  pp 35.9/43.8/59.1ms（帧读有效 ~2100t/s，含 rows 注入与 verify 算术），中断 5.5/5.9/5.9ms，
  漂移有界（122 档 84→76、254 档 93→100 平台），KV 0→9216 cells 振荡、专家恒 10240。
  目标 45-65/55-75/70-95：实测超上限 1-6%，瓶颈在帧 prefill（非 kernel，遵嘱不魔改）。
  修复的关键 bug：SESS_END 后 RAM store 旧对话使下次 START resume（root 不建）→ sess_fresh 强制 fresh；
  stb info 拒绝负高度 BMP → bottom-up 包装；SESSSTART 无下划线前缀匹配。
  GPU 已释放。soak 驱动 .agent-workbench/tools/sess_soak.py，结果 E:\Basalt2Flow\bench\results\soak_phase2.json。

## Phase 3 完成（2026-12-19，EagleHound basalt2flow 分支，未提交）

- 新增 eaglehound/agent_app/basalt_flow.py：BasaltFlowSession（冻结 SESS WS 协议，frame 头+二进制帧、
  LFW 单槽覆写+单在途流控、interrupt 插话/取消（aborted-finish 吞弃旧 turn 尾事件）、
  compact_every/token_watermark 自动 compact（近期 text_delta ≤200 字摘要）、sha256 dedup、
  最小 PNG 解码器（8bit 灰度/RGB/RGBA、滤波 0-4）+ JPEG SOF 尺寸解析）。
- 新增 observer.py：ObserverBody（零工具被动观察）+ VideoCapturer（ffmpeg rawvideo 管道、EOF 重启循环、
  spawn 注入可离线测试）+ PngSequenceCapturer。Observation 追加可选 rgb/width/height（零回归）。
- runtime.Agent 新增 commit_on_observation=False；gui.run_gui 新增 basalt_url/video_path/compact_every
  + EAGLEHOUND_BASALT_URL/VIDEO_PATH/COMPACT_EVERY，raw RGB 经 _encode_png 上面板。
- pyproject [tool.pytest.ini_options] 加 pythonpath=["."]，使 `uv run pytest` 直接可收集。
- 验证：uv run pytest -m "not simulation" → 85 passed, 15 deselected（基线 65 + 新增 20，含真实
  ffmpeg 解码测试，本机 D:\ffmpeg 存在）；ruff check 新增及改动文件全过。未跑真实网络/GPU。

## Phase 4 演进与并行开发就绪（2026-12-19 晚 ~ 2026-12-20 凌晨）

- **Basalt 引擎（`basalt2flow @ f58aa05`）**：在 Phase 3 基础上完成 5 项高频流式强化（原生 Qwen4 双帧 `SESS_FRAME_PAIR` `wpatch2` + `video_pad`、跳过 `RAM_PARK`、reader 线程并行 pre-patchify、1-step 提前 `prefetch`、动态 `effort` `off<->low` 与 post-compact `<|im_start|>user\n` 修复）。完整 8 提交补丁栈已导出至 `docs/basalt2flow/basalt_patches/`。
- **EagleHound C++20 原生客户端（`native/`）**：落地 DXGI Desktop Duplication + D3D11 三档 GPU 缩放 + WIC JPEG + WinHTTP WS + 500Hz `InputController`。5090 实机闭环速率达 **480p 10.5–16.1 Hz（62–95ms）**、**672p 8.2–11.2 Hz（89–122ms）**。
- **鼠标控制四项升级（`6e3fc39`）**：新增鼠标按键持续锁定（`mouse.hold` / `mb`）、微步平滑相对转向（`rx/ry` & `dx/dy`）与平滑拖拽（`drag_button`）、持续角速度扫描（`yaw/pitch`）、`MouseCalib` 配置段与 `--calibrate-mouse` 离线标定工具。
- **战略收敛与四套单本地模型场景**：空洞骑士 60fps 零样本动作微操与外置 API 双脑（`qwen4-max` ~1.8s）存在延迟/配合瓶颈，收敛回单本地 Qwen4-35B 高频流式，已落地 `profiles/bilibili_watch`、`profiles/minecraft_nav`（OVON 1:1 预演）、`profiles/cs_range`（`-insecure` 离线靶场）与 `profiles/go_board`。
- **并行开发总文档**：见 `docs/basalt2flow/PROGRESS_AND_PARALLEL_PLAN.md` 与 `docs/basalt2flow/RUNBOOK.md`。
- **服务器状态**：GPU 5 已释放（496 MiB / 32607 MiB, 0%），所有单测全绿（`eaglehound_native_tests.exe` 8 组全过）。


## Swarm continuation 2026-12-26

Step 0 local commits are recorded in the UX/deployment report. Track 2 added
shadow-safe RIL parsing, streaming type deltas, and elapsed-action metadata. Track
3 added the offline voice commander and localhost receiver. The complete local
non-simulation suite passed 149 tests, native build passed 17/17, and no desktop,
microphone, hook, or local GPU side effect was used. See
`docs/basalt2flow/benchmarks/ux_and_deploy_diag.md`.


## Swarm continuation 2026-12-26

- Track A host FIFO and compactor tests passed 2/2. The real Basalt KV slot and
  atomic primary/backup switch are still not implemented, so no A1 long-run
  latency or OOM evidence exists.
- Track B confirmed the requested 33 GB NVFP4 model and existing true-model 480
  question route34 evidence. A new fmt45 packet injection driver is still needed
  for a valid 34a/34b quantization-versus-scaling table and single-ViT ablation.
- Track C installed sherpa-onnx 2.0.4 and the SenseVoice INT8 model. The bundled
  Chinese WAV decoded correctly. Warm CPU P95 was about 127 ms, cold start was
  about 1.37 s, and localhost loopback delivery was 4.82 ms. No live microphone
  or desktop input was used.

## Live Desktop + Always-On Voice UX 收口（2026-12-26 晚）

- 桌面/围棋/B 站场景启用指令门控 `STANDBY`（未收到用户指令或动作 `done: true` 时硬拦截 OS 键鼠输入，隔离 `[AUTHORIZED_USER_COMMAND]` 与 `[SCREEN_OBSERVATION]`，新增自控制台点击防护与任务栏右下角“显示桌面”防误触，无点击/滚轮/拖拽时不再抢鼠标）。
- `InputController` 自动兼容 Qwen4-VL 原生 `[0, 1000]` 网格坐标与原始像素坐标归一化到 `[0.0, 1.0]`，修复点击被截断到 `(1.0, 1.0)` 导致浏览器反复最小化/还原的问题。
- `scripts/voice_commander.py --live` 切换为常驻自适应 RMS VAD（180 ms pre-roll、380 ms 停顿切分、2.6 s 长句流式分段、内存直传免落盘、启动预热 SenseVoice、`F8` 单键静音切换，避免 `Alt+Esc` 修饰键冲突），并修复 `LoopbackCommandSender.send()` 调用。
- 回归通过：`native\build.cmd` 全绿、`eaglehound_native_tests.exe` 全过、`native\tests\mock_session.py` 20/20 OK、Python 非仿真 `pytest` 149 passed。
