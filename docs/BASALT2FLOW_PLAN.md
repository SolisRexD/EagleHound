# Basalt2Flow 任务计划与工程规格书

> **用途**：本文件汇总了基于 **Basalt + Qwen4-35B-A3B (NVFP4)** 改造高频全双工流式视觉推理后端、并对接 **EagleHound** 的完整架构结论与分阶段执行计划。可直接作为总规格书交给 **Codex / 多代理开发团队** 按 Phase 逐步实施与验收。

---

## 1. 目标与范围边界

### 1.1 当前阶段核心目标（Milestone 1）
- **先不强依赖游戏或真机执行器**：首期核心里程碑是让 **RTX 5090 服务器上的 Qwen4-35B-A3B 能够持续实时看画面（视频流 / 屏幕流 / 相机流），低延迟流式输出画面理解与结构化状态/意图，并支持自动上下文压缩与中途人工插话**。
- 量化参考目标（单卡 RTX 5090 32GB）：
  - 单帧视觉编码 + 增量 Prefill + 短动作/短理解输出（~25 tokens, `reasoning_effort="off"`）端到端闭环延迟压进 **40~80 ms 级（10~20 Hz 能力）**；
  - 连续运行数千帧（超过原版 4096 张图上限）不 OOM、不掉速、不报错；
  - 人工插话可在 **< 15 ms** 内于当前解码窗口边界安全中断并接管上下文。

### 1.2 本地目录与只读红线
| 路径 | 角色 | 权限约定 |
|---|---|---|
| `E:\Basalt2Flow\basalt` | Basalt 原始参考源码 | **严格只读**（保留干净基线用于对照和 diff） |
| `E:\basalt` | Basalt 改造工作副本 | **可读写**（所有引擎与服务端改造在此进行，建议新建专用 git 分支） |
| `E:\Basalt2Flow\models\Qwen4-35B-A3B-NVFP4.basalt` | 模型权重包（32.02 GB，已传完） | **只读** |
| `E:\EagleHound` | 智能体与客户端工程 | **可读写**（新增 `BasaltFlowSession`，适配连续视觉理解与测试） |
| 目标运行环境 | 远程 Linux 容器（RTX 5090 32GB `sm_120` + CUDA 13 + GCC 13+ + R580+ 驱动） | 在容器内直接源码编译运行，无需 Docker-in-Docker |

---

## 2. 必须遵守的架构约束与显存账本（防踩坑指南）

任何修改 `E:\basalt` 的代理必须先遵守 `E:\basalt\AGENTS.md` 与 `E:\basalt\CONTRIBUTING.md`，并牢记以下 **Qwen4-35B-A3B (`qwen4exp` / `kA3b`)** 架构事实：

1. **模型混合结构（40 层）**：
   - **30 层 GDN（Gated DeltaNet 线性循环）** + **10 层 QSA（稀疏注意力 + Indexer，每 4 层 1 个）**；
   - `n_embd = 2048`，256 路由专家 Top-8 + 1 共享专家，Layer 1 挂载 PLE N-gram 查表，内置 **DFlash 2** 块草稿器（一次猜 7 token，结构化输出在 5090 上可达 ~1,080–1,177 tok/s）。
2. **核心不变量：Running State 不可逆**：
   - 会话状态 = **10 层 QSA KV Cache（int8 仅 11.8 KB/token，nvfp4 仅 7.0 KB/token）** + **固定 ~65 MB 的 Running State**（30 层 GDN 循环矩阵 + PLE 历史 + 10 层 Indexer 未满块尾巴，见 `src/models/qwen4exp/conversation/conversation_state.cpp`）。
   - **严禁**试图通过单纯减小 `seq_len` 或挖空中间 token 来“回滚/删除历史帧”——GDN 状态是原地不可逆递推更新的！
   - 任何回滚、换任务或上下文压缩，必须通过 **Checkpoint 恢复（如 `root_at` 锚点）** 或 **窗口边界 `commit(keep)` 后单向追加** 实现。
3. **不动底层算子红线**：
   - **不要修改** `src/models/qwen4exp/kernels/`、`src/kernels/`、`src/prefill/` 下的 Blackwell CUDA 量化/矩阵乘内核；
   - **不要破坏** 原有 `GEN` / `GENI` / `GENT` / `ENC` / `ENCM` 协议和现有单元测试。
4. **RTX 5090 (32 GiB) 显存账本与推荐启动配置**：
   - 256×40 NVFP4 路由专家全驻 VRAM：**16.87 GiB**；
   - 非专家固定开销（Dense + Head + HC + DFlash 2 + 工作区）：**~4.5 GiB**；
   - Running State：**~65 MB**（额外预留 1 个显存锚点槽也仅 +65 MB）；
   - 常驻视觉塔（Phase 1 改造后）：**~0.5–1.0 GiB**；
   - KV Cache（`--kv int8`，32K 上下文仅 **~0.37 GiB**，64K 仅 **~0.74 GiB**）；
   - 剩余安全余量：**~8–9 GiB**；
   - 宿主机内存建议开启 `--ple-io ram`（锁 10.73 GiB N-gram 表，彻底消除 SSD 随机读抖动）。

---

## 3. 原版 Basalt 在高频视觉流下的 5 个实锤瓶颈

基于对 Basalt 全栈代码的精读，改造必须逐一消灭以下 5 个瓶颈：

1. **视觉借还显存与整卡同步**：`--vision dynamic` 每次编码都在 `src/models/qwen4exp/serve/vision.cpp` (`vis_attach` / `vis_detach`) 中执行 `cudaDeviceSynchronize()`、踢出尾部 MoE 专家、拷入 ViT、算完再通过 PCIe 把专家拷回显存。
2. **文件落盘与多次拷贝绕路**：`serve/engine/process_control.py` → `ENCM` 走临时图片路径写 SVE 文件 → 存进主机 RAM `MediaCache` → 写 `SVM1` 清单 → `GENI` 再拷回显存。
3. **每帧全量历史 ID 重发与前缀扫描**：`serve/engine/process_solo.py` 遇到图像请求会退回 Python 分词，把从第 0 个 token 开始的整段历史几万个 `token_id` 拼成逗号字符串发给 C++，再走 `parse` / `starts_with` 全量比对。
4. **逐帧无意义 D2H Checkpoint**：`src/program/serve/request_prefill.cpp` 默认在每张图的 `media_prefix_at` 和 `media_at` 边界切分 Prefill 并拷贝 ~65 MB Running State 到主机内存，20 Hz 下会制造 2.6 GB/s 无效 PCIe 拷贝。
5. **长时运行硬上限与上下文膨胀**：`include/basalt/models/qwen4exp/decode/conversation_snapshot.hpp` 硬编码 `kRunningMaxImages = 4096`，且缺少主动压缩/滚动重置接口。

---

## 4. 分阶段可执行任务清单

### Phase 0：5090 编译验证与基线延迟拆解（零侵入，先拿真实数据）
- **目标**：在 5090 Linux 容器内把原始 `E:\basalt` 编译跑通，并建立自动化逐段延迟基准脚本。
- **执行步骤**：
  1. 在 `E:\basalt`（同步到 5090 容器后）仅编译 Qwen4：
     ```bash
     cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DBASALT_MODELS=qwen4exp
     cmake --build build
     ./bin/basalt doctor
     ```
  2. 基线启动：
     ```bash
     ./bin/basalt serve /path/to/Qwen4-35B-A3B-NVFP4.basalt \
       --kv int8 --ple-io ram --max-context 32768 --vision dynamic --media-cache
     ```
  3. 在 `E:\basalt` 外（或测试脚本目录）编写 `bench_stream_baseline.py`：
     - 用一组连续真实画面（50 帧，分别测试每帧 64 / 128 / 256 visual tokens）；
     - 固定 `reasoning_effort="off"`，输出简短结构化画面描述 JSON（~25 tokens，开启 Grammar `strict: true`）；
     - 记录并打印每一帧的分段耗时（P50 / P95 / P99）：`图片编码传输`、`ENCM (含借还专家)`、`Prefill (含 Checkpoint)`、`TTFT`、`Decode (tok/s & DFlash2 接受率)`、`总闭环 ms`。
- **验收标准**：
  - `basalt doctor` 全绿；
  - 产出可读的基线数据 JSON/Markdown 报告，作为 Phase 1~3 的优化对照基准。

---

### Phase 1：5090 视觉塔常驻显存（`--vision resident`）
- **目标**：彻底消除每帧 `vis_attach` / `vis_detach` 借还专家显存与整卡同步开销。
- **重点源码坐标**（均在 `E:\basalt`）：
  - `src/models/qwen4exp/serve/vision.cpp`（`vis_attach`, `vis_detach`, `enc_command`）
  - `src/models/qwen4exp/load/vision.cpp` / `src/models/qwen4exp/load/memory_plan.cpp`（启动显存规划与预留）
  - `src/vision/encoder_cuda.cu`（`arena_bytes`, `attach`, `encode`）
  - `data/flags.toml` + `tools/flags/gen.py`（若新增 CLI/配置开关，必须经由 `flags.toml` 生成）
- **设计要点**：
  1. 在 `--vision` 支持常驻模式（或当 5090 显存富余时由参数 `--vision resident` 开启）：启动阶段一次性为 `vis_enc` 分配固定显存（按配置的单帧最大视觉 token 预算计算 `arena_bytes(max_frame_tokens)`），直接 `attach` 且**永不 `detach`**；
  2. 显存规划扣减这块固定视觉显存后，再给专家缓存和 KV 池分配剩余显存（5090 上 256 专家依然 100% 常驻）；
  3. 编码单帧时跳过专家踢出、跳过专家回填、跳过不必要的整卡 `cudaDeviceSynchronize()`。
- **验收标准**：
  - 跑 Phase 0 的 50 帧压测脚本：单帧编码耗时大幅下降且无专家换出（`decode expert cache hit rate = 100.0%`）；
  - 与原版 `--vision dynamic` 在相同图像上的输出 embedding 逐 bit（或误差在数值容限内）一致；
  - 现有视觉与服务单测通过。

---

### Phase 2：C++ 持久流式会话协议 & 上下文压缩管理接口
- **目标**：绕开“全量重传历史 IDs + 临时文件落盘 + 逐帧 D2H Checkpoint”，在 C++ 引擎内实现真正的增量流式视觉会话与上下文滚动压缩。
- **重点源码坐标**（均在 `E:\basalt`）：
  - `src/program/serve/protocol.cpp`（利用 `reader_` 线程与 `read_exact` 支持二进制/流式命令）
  - `src/program/serve/commands.cpp`（命令分发）
  - `src/program/serve/request_prefill.cpp` / `decode_loop.hpp`
  - `src/models/qwen4exp/serve/vision.cpp`（直接复用已有的 `Engine::slot_embeddings()` 与增量 `Engine::vis_ensure()`！）
  - `src/models/qwen4exp/conversation/conversation_state.cpp`（`root_at` 锚点保存与 65 MB 状态恢复）
  - `src/platform/shared_memory.cpp`（可选：同机零拷贝传原始 RGB 帧）
- **新增流式指令契约（保持原有 `GEN`/`GENI`/`ENC` 100% 不受影响）**：
  1. **`SESS_START <max_new> [sampling/grammar...] <nbytes>\n<system+tools+task UTF-8>`**
     - 初始化持久会话，用 C++ BPE 分词并完成首次 Prefill；
     - 在末尾立即保存一份 **`root_anchor` Checkpoint**（仅 ~65 MB，优先保存在 VRAM 锚点槽或锁页内存），作为后续无限滚动压缩的干净起点。
  2. **`SESS_FRAME <n_img_bytes> <w> <h> <max_vis_tokens> <n_text_bytes>\n<raw RGB/JPEG bytes><delta text UTF-8>`**
     - 由常驻 `vis_enc` 直接从内存字节（免写盘 PNG/SVE/SVM1！）编码出图像特征向量；
     - **直接留在 GPU 显存（或免二次落盘）** 调用 `slot_embeddings()` 注入当前 `live` 末尾，并走 `vis_ensure()` **仅增量上传本帧 M-RoPE 坐标**；
     - 追加本帧附带的极短增量文本（如时间戳、传感器/状态提示、`<|im_start|>assistant\n<think></think>`），**禁止每帧触发 `media_prefix_at` / `media_at` 的 D2H Checkpoint 拷贝**。
  3. **`SESS_STEP <max_new> [effort=off|low] [grammar=...]`**
     - 紧接当前 `live` 状态直接进入 `decode_loop`（启用 DFlash 2 + Suffix Drafter + C++ Grammar），流式吐出 `T <id>` 与 `SESS_DONE <metrics>`；
     - 结束后已提交状态原地留在 `live`，无需退出会话。
  4. **`SESS_INTERRUPT`（复用带外 `STOP` 原子标志）**
     - `reader_` 线程立刻置 `stop_req = true`，GPU 在当前 3~8 ms 验证窗口边界刹停，保留已提交上下文；随后可直接 `SESS_USER <nbytes>\n<人工插话>` 注入用户指令并继续。
  5. **`SESS_COMPACT <n_summary_bytes>\n<summary UTF-8>`（上下文管理与丢弃接口）**
     - 瞬间恢复 `root_anchor`（重用已算好的 System Prompt + 工具定义，0 重算！），清零当前帧计数与旧 KV/图像表，把极简摘要（100~200 tokens）Prefill 进去作为新起点；
     - 彻底解除 `kRunningMaxImages = 4096` 上限和长时 KV 增长问题。
- **验收标准**：
  - C++ 集成测试：连续注入 **500 帧**（每 80 帧自动触发一次 `SESS_COMPACT`），全程零 OOM、零报错、延迟稳定无漂移；
  - 模拟解码中途发 `SESS_INTERRUPT` + 注入人工插话，验证中断延迟 < 15 ms 且后续回复语义连贯；
  - 单帧全链路耗时对比 Phase 0 基线显著下降（目标 40~80 ms 级）。

---

### Phase 3：Python 流式网关 + `EagleHound` 实时画面理解适配与联调
- **目标**：打通从画面采集 → WebSocket 流式推理 → 实时画面理解输出 + 人工插话的完整端到端 Demo，不依赖游戏/机器人即可完整验收。
- **改造范围 1（`E:\basalt\serve\`）**：
  - 新增轻量 WebSocket（或异步二进制流）服务端点，例如 `/v1/stream/session`，直接把客户端帧和指令桥接到 Phase 2 的 `SESS_*` 管道命令，并做反分词 + `OutputParser` 实时推送 `text_delta` / `tool_call` / `turn_finished` / `metrics`。
- **改造范围 2（`E:\EagleHound\eaglehound\agent_app\`）**：
  - 新增 `basalt_flow.py` 实现 `InferenceSession` 协议（对齐 `inference.py` 的 `start` / `push_observation` / `commit_observation` / `push_tool_result` / `push_user_message` / `cancel_turn` / `events` / `close`，并新增 `compact(summary)` 钩子），替代原先 `websocket.py` 里往音频包硬塞视频帧的 vLLM-Omni 适配；
  - 审查并按需扩展 `runtime.py`（`Agent`）：
    - 支持**纯实时画面理解模式**（可搭配一个无动作的 `ObserverBody` / 屏幕流 / 本地视频回放源，持续按帧率或帧变化阈值推帧，实时流式输出对画面的连续理解，无需真实游戏或机器人）；
    - 增加**自动上下文压缩策略**（按帧数或 token 水位触发 `compact()`，将近期摘要或观察日志回填，丢弃旧帧）；
    - 保持已有“用户随时插话 → 立即取消旧回复并重答”的交互体验。
- **验收标准**：
  - `E:\EagleHound` 原有 `pytest -m "not simulation"` 全部通过 + 新增 `BasaltFlowSession` 单元测试与本地回环测试通过；
  - 实机端到端演示：用一段动态视频或桌面实时画面作为输入源，5090 持续以高帧率（如 5~15 Hz）实时理解并输出画面变化，且中途人工插话提问能毫秒级打断并准确回答。

---

### Phase 4（后续进阶，Phase 3 验收后再立项）
1. **双 CUDA Stream 视觉-语言重叠**：在独立 CUDA Stream 上异步编码下一帧画面，与当前帧 Decode 时间完全重叠，冲刺亚 40 ms 延迟。
2. **接入 `EagleHound` 执行器**：将验收通过的 `BasaltFlowSession` 直接无缝接入 `GameBody`、MuJoCo 仿真以及后续无人车 / 机器狗 / 无人机真机控制闭环。

---

## 5. 给 Codex / 多代理分工的执行建议

如果你要把本计划交给 Codex（并可能调度多个子代理）执行，建议按**严格串行 Phase + 仓库隔离分工**，避免并发修改冲突：

1. **先跑 Phase 0（单代理 + 5090 实机）**：拿到基线数据前不要改 C++ 代码。
2. **Phase 1 & Phase 2（C++ 引擎代理，只改 `E:\basalt`）**：
   - 指令明确约束：“严格阅读 `E:\Basalt2Flow\BASALT2FLOW_PLAN.md` 与 `E:\basalt\AGENTS.md`，只在 `E:\basalt` 新分支上开发，不动 `src/models/qwen4exp/kernels/`，每完成一个 Phase 先跑通编译与回归测试。”
3. **Phase 3（Python / EagleHound 代理，改 `E:\basalt\serve\` 与 `E:\EagleHound`）**：
   - 协议定稿后（Phase 2 定义好 `SESS_*` 行/帧协议与 WebSocket JSON Schema），就可以与 C++ 开发并行编写 `BasaltFlowSession`、纯画面理解 `ObserverBody` 及 Mock 单元测试，最后到 5090 联调。
4. **验证门禁（独立 Review / 测试步骤）**：
   - 任何涉及 `E:\basalt` 的改动，必须验证：① 原有 `GEN`/`GENI` 兼容无回归；② 500 帧长跑无显存泄漏（监控 `nvidia-smi` 显存平稳）；③ 实测分段延迟表对比 Phase 0 确有显著提升。

---

## 6. 采集与传输分层约定（归属 EagleHound「身体抽象」的顺带优化项）

取帧方式、硬件缩放与硬件编码强依赖具体终端设备，**不属于通用推理引擎核心**，按 `EagleHound` 三块架构严格隔离在 **Body（身体抽象）** 侧，作为 Phase 3/4 的顺带优化项：

- **推理端契约保持设备无关**：`Basalt2Flow` 服务端仅约定接收轻量二进制图像帧（首选已缩放到目标分辨率的二进制 `JPEG` 或原始 `RGB` 字节，禁止 Base64/PNG 膨胀；未来外场弱网再可选接低延迟无 B 帧 H.264 + 5090 NVDEC 解码适配层）。
- **Body 侧按设备独立演进**：
  - Windows 桌面/游戏 Body：优先用 DXGI (`dxcam`/WGC) + GPU 缩图 + `turbojpeg` 二进制发帧（替代慢速 GDI + PNG + Base64），采集+传输压在 ~3–5 ms；
  - 无人车/机器狗/无人机 Body：按板载硬件能力走 V4L2/ISP/RGA/NVENC，上行仍统一产出推理端约定格式。

