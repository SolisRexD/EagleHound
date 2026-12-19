# 推理引擎与模型权重改造方案（basalt + Qwen4-35B-A3B）

目标：Skydive 式持续视觉理解 + 实时动作，决策 ≥5Hz，单动作端到端 <200ms。
现状边界（已实测）：MiniCPM-o duplex 在 5090 eager 下解码 ~20 tok/s，1s 单元边界不可绕过，
CUDA graph 池 7GiB 在 32GB 卡上 OOM。应用层优化已到顶，必须改引擎/权重。

## 选型结论

基座：**basalt**（github.com/jesdga95/basalt，MIT，C++/CUDA + Python server，Blackwell sm_120 原生）。
权重：**Qwen4-35B-A3B**（2026-12 开源旗舰，MoE 35B 总 / ~3B 激活，图像+视频理解，1M 上下文）。

关键实测数据（basalt 官方 docs/models/qwen4-35b-a3b.md，RTX 5090 @400W，int8 KV）：

| 解码场景 | 无 drafter | MTP | DFlash2 |
|---|---|---|---|
| 对话 | 313 tok/s | 392 | 445 |
| **结构化输出（ACTION JSON 属此类）** | 313 | 529 | **1080** |
| 散文 | 313 | 346 | 369 |

- 32GB 单卡可全专家驻留；NVFP4 pack 一条命令部署：
  `basalt serve Qwen4-35B-A3B-NVFP4.basalt --kv int8 --max-context 262144 --ple-io ram --vision dynamic`
- 视觉：`--vision dynamic`，编码器借用 expert-cache 槽位，帧间不占显存；
  图像 ≤16384 merged tokens，视频默认 2fps、预算可调（`--video-max-tokens`）。
- 已有机制可复用：slot 内 KV 常驻 + 三检查点（system / 最近两轮）、RAM/disk 会话 park、
  长 prompt 与解码并行读、请求取消（`end=cancelled`）、`/sleep` `/wake` 显存让渡。
- **缺口**：无原生 duplex/连续帧 append；prompt 按块读（≤16384 tokens/块），不是 token 级流式输入。

对比当前 MiniCPM 路线：结构化 ACTION 生成从 ~1.5s（30 token @20tok/s）降到 ~30ms（@1080tok/s），
这是 5Hz 决策可行的前提。

## 分层改造

### A. 引擎层（fork basalt，改动集中在三处）

1. **增量视觉帧 append**：新帧经 vision sidecar 编码后直接追加到当前 slot 的 KV，
   不重读历史。复用现有 checkpoint/park 机制维护一致性；帧 token 预算按 448–768px 小图控制
   （每帧几百 token，5Hz 下 ~2–3k token/s 增量，int8 KV 约 11.8KB/token，需配滑动窗口淘汰旧帧）。
2. **帧编码与解码并行 + 抢占**：basalt 已支持长 prompt 在独立线程与解码并行；
   扩展为帧到达即编码、新帧可打断当前 ACTION 生成（取消机制已有），实现"边看边动"。
3. **连续输入 API**：暴露 WebSocket 端点，协议对齐现有 `WebSocketInferenceSession`
   （`input_audio_buffer.append.video_frames` 语义可直接映射为帧 append），
   输出沿用 text delta + ACTION 行，Agent/Body 层零改动。

### B. 权重层（LoRA SFT → 融合 → 转 pack）

1. 数据：游戏帧序列 + 标注 ACTION（含"不动/等待"负样本），教模型两件事：
   ACTION schema 合规、**何时该动何时不该动**（turn policy 的模型化）。
2. 训练：HF `Qwen/Qwen4-35B-A3B` BF16 + PEFT LoRA（MoE 只训 attention/dense 投影，专家冻结起步）。
3. 导出：merge LoRA → basalt 转换器产 NVFP4 pack（官方 pack 即从 BF16 checkpoint 构建，
   工具链在 repo 内；DFlash2 drafter section 可沿用官方 pack 的）。
4. 注意：Linux 版 basalt 文档未确认运行时 LoRA 热加载（Mac 分支有 PEFT fused export），
   稳妥路线是离线 merge 后转 pack，不依赖运行时 adapter。

### C. 智能体层（本仓库，改动最小）

- `WebSocketInferenceSession` 增加 basalt backend 分支（协议映射，而非新客户端）。
- 策略过渡：M1 客户端定时 commit 驱动 → M2 模型 LoRA 学会自主输出 → M3 引擎原生 turn policy。
- Body/GUI/动作序列全部复用，不动。

## 里程碑

- **M0 基线验证**（不占 GPU 即可开始下载）：容器拉取 NVFP4 pack，5090 单卡跑通
  `--vision dynamic`，实测"单帧 → ACTION JSON"延迟与解码速度，确认 1080 tok/s 量级。
- **M1a 零 C++ 流式闭环**：用 basalt 现有原语（session_id 槽位续话 + ENCM 图像嵌入句柄 +
  检查点前缀复用 + sidecar 并行编码）做"每决策一请求"的增量帧循环，WS 网关映射现有客户端协议，
  用现有探针实测 5Hz 帧流下的决策延迟与 KV 复用率。
- **M1b 引擎级增量帧**（仅当 M1a 实测请求边界开销成为瓶颈）：fork basalt，在运行中窗口内
  直接 append 帧 token（C++/CUDA），实现真正 token 级全双工。
- **M2 权重 SFT**：采集空洞骑士帧+动作数据，LoRA 训练，转 pack，对比 ACTION 合规率与误动率。
- **M3 原生策略**：模型自主决定输出时机，去掉客户端 commit 驱动。

## 源码级调研结论（2026-12-18，basalt HEAD 68de86b，源码已拉取）

本地副本 `E:\basalt`，容器 `/root/basalt`（源码构建，CUDA 13.0 + GCC 13.3 + Ninja）。

**已有原语（比预期完整，M1 大概率不需要动 C++）**：

- **held prompt**：`PROMPT <nbytes>+text` 在请求解码期间即可 tokenize 并持有（`PROMPT <handle> <n>`），
  `BGEN #<handle>+ids` 引用；`PMATCH` 报告槽位对话与新 prompt 的最长公共前缀（含 turn 检查点）。
- **图像嵌入句柄**：`--media-cache` 开启 `ENCM`，编码一次返回 `media=<handle>`（LRU 256MiB），
  后续请求经 `SVM1` 文件引用句柄，**不重编码**；图像块边界自带 KV 检查点（"改后缀问题从检查点续读"）。
- **并行读**：continuous batching 下 prompt 在解码窗口旁读（`prefill_chunk(r.beside)`），
  `BYIELD`/`YIELDED` 协作让路，`BSTOP`/`STOP` 取消；Qwen4 混合架构（30 层 gated delta-net +
  10 层 QSA 稀疏注意力）的递归状态有 `running_state` 检查点，天然适合流式续读。
- **会话续话**：OpenAI API 请求字段 `session_id` + `pin_session` 把对话钉在槽位上；
  `/v1/answer_now` 可让思考中的请求立即作答（打断思考的原语）。
- **视觉 sidecar**：`basalt-vision` 独立进程（`ENC`/`ENCV`），帧编码与主引擎天然并行。

**M1a 流式循环设计**（每决策 ~200ms 预算）：

1. 帧到达 → sidecar `ENCM` 编码（与上一动作解码并行）→ 句柄。
2. 新 prompt = 槽位检查点前缀 + 新帧句柄 + 固定"输出 ACTION"后缀 → `BGEN` 从检查点续读，
   只为新帧付 prefill（几百 token），历史帧 KV 不重读。
3. ACTION JSON ~30 token @1080tok/s ≈ 30ms 生成；请求边界 + 编码 + prefill 是主要待测开销。
4. 上下文增长：5Hz × 每帧数百 token ≈ 1–2k token/s，262k 上下文约撑 2–4 分钟；
   M1a 先用小帧（448–768px）+ 定期会话重置兜底，滑动窗口淘汰旧帧（`kv_trim`）留 M1b。

**改造锚点**（M1b/M3 用）：`serve/engine/process.py`（协议总览）、`process_batch.py`（BGEN/PROMPT）、
`process_control.py`（ENCM）、`engine/vision.py`（sidecar）、`src/models/qwen4exp/serve/`
（prompt_read.cpp / vision.cpp / session.cpp）、`docs/architecture/continuous.md`、`serving.md`。

**pack 体积澄清**：34.4GB 文件大头是 IQ4_NL n-gram 表（PLE），从 SSD 读或 `--ple-io ram`
锁 10.7GB 内存；显存 = NVFP4 专家 + ~4.5GiB 非专家开销 + KV，32GB 卡可行。

## 风险与待确认

- basalt 无原生 duplex；但 held prompt + 媒体句柄 + 检查点复用可能已覆盖 5Hz 需求（M1a 先验证），
  真正 C++/CUDA 开发量推迟到 M1b 按实测数据决定。
- NVFP4 pack 下载源（HF `jesdga/Qwen4-35B-A3B-Basalt`）国内速度待测，必要时镜像/代理。
- LoRA→pack 转换工具链对 Qwen4 MoE 的支持需 M0 时验证。
- 共享 GPU：M0 起按 lab 规则申请单卡，5090 全专家驻留约需 20GB+，32GB 卡可行。
- Qwen4-35B-A3B 是 VLM 非 Omni：无语音 duplex，但本项目只要视觉→动作，正好不需要 TTS。

## 参考

- basalt repo/docs：models/qwen4-35b-a3b.md、running.md、model-file.md、configuration/examples.md
- 权重：HF `Qwen/Qwen4-35B-A3B`（BF16）、`jesdga/Qwen4-35B-A3B-Basalt`（NVFP4/MXFP8/STQ packs）
- 当前 MiniCPM 实测与引擎边界：`.agent-workbench/REMOTE_STATE_20261218.md`
