# Phase 2 设计：SESS_* 持久流式会话协议与上下文压缩

基于三路源码调研（传输/状态不变量/控制语义），全部结论带 file:line 证据。分支 basalt2flow（Phase 1 已提交 85435e9）。

## 0. 总判断

持久会话的全部底层原语已存在：BSlot 跨请求保留 ids/checks/guard（state.hpp:464-500）、SGEN 定向执行（commands.cpp:351）、PROMPT handle 常驻（prompt_handles.cpp:45）、BSTOP 按槽刹停（commands.cpp:260）、checkpoint mount/restore、slot_embeddings 位置注入（vision.cpp:201）、read_exact 二进制帧（protocol.cpp:347，GENT 先例）。SESS_* 是在这些原语上加一层显式命名生命周期，**纯增量命令，GEN/GENI/ENC 零改动**。

## 1. 传帧选型（问题 1）：推荐方案 B（read_exact 二进制帧）

- GENT 已证明 stdin 二进制块端到端可行：reader 线程解析头行→read_exact(nbytes)→就地处理→改写行入队（protocol.cpp:366-438）。SESS_FRAME 完全复用该模式，对现有 text 协议零破坏。
- 方案 A 的跨平台故事是断的：shared_memory.cpp Linux 端是 memfd+抽象 socket SCM_RIGHTS（:195-262），Python 必须新写领 fd 客户端；唯一使用者 ram_table 是 C++↔C++，无 Python 对接可复用。还要解决大小定死/owner 选举/就绪同步（仍靠 stdin 行）。
- 性能上 A 无实质优势：省的仅"管道→进程内存"一次 ~3MiB memcpy（~1-3ms），被预处理与编码淹没。零落盘收益 A/B 全额相同。
- 零落盘链条：图像字节本就在 Python 内存（image_source.py:172/247）→stdin.buffer.write（先 flush，frame_pipes 已 write_through 且关 CRLF）→C++ encode_image 字节入口已存在（session_swap.cpp:291）→RGB 直构 Image 跳过 stb（Image={w,h,vector<uint8_t>}，preprocess.hpp:16）→encode 输出 rows 留在引擎→slot_embeddings(pos=p) 直接注入，**全程无 .img/.part/.sve 文件**。
- 耗时评估：管道 RGB 3MiB ~1-3ms（JPEG 0.1-0.3MiB 亚毫秒）；stb JPEG 解码 10-30ms（RGB 免）；bicubic/normalize/patchify 数 ms（客户端按 canvas 尺寸供帧可免 resize，GDI StretchBlt 已缩放）；H2D patches=tokens×12288B（68 档 0.8MiB）；编码 9/16/27ms（Phase 1 实测）。
- 推荐帧格式：fmt=rgb + 精确 canvas 宽高（免解码免缩放）；JPEG 兜底。

## 2. 协议契约（wire，引擎 stdin/stdout）

| 命令 | 载荷 | 响应 |
|---|---|---|
| SESS_START <max_new> [grammar=<JSON>] <nbytes> | system+tools+task UTF-8 | SESS_READY <sess> <root_len> |
| SESS_FRAME <sess> <n_img> <fmt> <w> <h> <n_text> | img bytes + delta text | SESS_FRAME_OK <sess> <pos> <n_vis> <enc_ms> |
| SESS_STEP <sess> <max_new> [tail=<nbytes>] | 可选尾部文本（effort turn 等） | T <id>… SESS_DONE <sess> <gen> <pp_ms> <tg_tps> <acc> end=stop\|cancel\|length |
| SESS_INTERRUPT <sess> | 无 | SESS_DONE … end=cancel（定向原子标志） |
| SESS_USER <sess> <nbytes> | 人工插话 UTF-8 | SESS_USER_OK <sess> <pos> |
| SESS_COMPACT <sess> <nbytes> | 摘要 UTF-8 | SESS_COMPACT_OK <sess> <root_len> <pos> |
| SESS_END <sess> | 无 | SESS_END_OK |

- sess=槽位号；v1 单会话钉住 solo slot（防 idle expiry/park 回收），多会话后续。
- 二进制分帧仿 GENT：reader 线程 read_exact 收帧字节挂序号表，主循环收 SESSFRAME @seq 行。
- effort 分层：C++ 不渲染方言 prompt；SESS_STEP 的 tail= 载荷由客户端（serve）渲染 effort 尾部 turn 后附上，引擎只负责追加+解码。off/low 切换的方言渲染（effort_end 三件套）在 Phase 3 serve 层启用。

## 3. 跨步状态不变量（问题 2）

核心不变量：committed_pos == live.size() == p；悬置 token x = 最后一个已发送但未喂回的 token（state.hpp:457，reply_rows.hpp:3，decode_loop.hpp:355）。

SESS_FRAME 追加顺序（严格）：
1. 补喂 x（pos=p）：read_windows/decode_kept 原语（session_request_read.cpp:505-537），逐 token 喂入全 commit、丢弃 pick；
2. delta text tokens：prefill_chunk；
3. 帧 rows：slot_embeddings(pos=p)（或与 text 合并走 PrefillImageSpan 一趟读，session_request_read.cpp:194-249）；
4. p 前移，live/req_imgs/live_imgs 账本同步追加。

- fold_p0 镜像：SESS_START prefill 读到 n-1，末 token 作首窗口 row0（与 GEN 一致，request_prefill.cpp:94）。
- ple_prev[2]/ple_hist：driver 每 token 自动推进（batch_execution.cpp:325，layer_run.cpp:452），checkpoint 全覆盖（conversation_state.cpp:160/298，slots.cpp:331/360），恢复后 ple_prev==live 末两 token。**无需新代码**。
- 增量 M-RoPE：纯追加 diff_pos≥uploaded_to → 只上传增量区间、免 cudaDeviceSynchronize（vision.cpp:69-72/83-161）。needs_sync 仅重写已上传区间或新 acquire range 触发——流式单调追加永不命中。
- COMPACT 重置图像计数须同步动 4 处：vis_slot[b].imgs（vis_set({},false) 连带 off/dirty/uploaded/rope offset）、程序账本 req_imgs/live_imgs/BSlot.imgs、checkpoint imgs 前缀校验（conversation_state.cpp:88）、running head 图像段（slots.cpp:361-368 重建）。

## 4. 零逐帧 Checkpoint 与 SESS_COMPACT（问题 3）

- SESS_FRAME 不走 read_prompt 锚点循环：新 sess_append 路径只复用 prefill_chunk+slot_embeddings，turn_at/media_at/media_prefix_at 不产生，slot_turn_checkpoint 对 sess 槽跳过。现有 --prompt-cache 0 是全有全无（连 root 一起关）不可用；锚点抑制按会话模式（Sess 结构标志），不改全局 flag。
- SESS_START 末尾：checkpoint_at(root_at, kRoot) 一次（~65MB running state D2H；root 钉住机制现成，conv_cache.hpp:461 eviction 跳过 root）。checkpoint 只存 running state，KV 靠 positional 前缀不变式留在 arena。
- SESS_COMPACT 序列（仅 idle 时允许）：
  1. checkpoint_mount(root)：restore_running_from + set_history + indexer spare row 修复（slots.cpp:357-387），GDN/PLE/indexer 整体回到 root_len；
  2. live = root ids；丢弃非前缀 checkpoint（merge_prefix_checkpoints 现成）；
  3. vis 4 处重置（§3）；
  4. kv_trim(root_len)：只 unmap keep 之后弹性页、不动前缀内容（slots.cpp:148-175）；trim_due_ 异步→等 trims_due_apply 再报 OK；
  5. 摘要 tokenize + 正常 suffix prefill（restore 路径本就是最长前缀匹配+只读新 suffix，request_restore.cpp:84，无需新 prefill API）。
- 安全性：截断安全（mount 整体替换不可逆递推 + KV 前缀完好）；**平移复用不安全**（RoPE 位置烘焙，conv_cache.hpp:6-11）。
- 4096 图上限：kRunningMaxImages 是 head 结构常量（conversation_snapshot.hpp:92），不改常量；每 80 帧 COMPACT 重置计数→存活图≤80，上限自然解除。

## 5. 复利优化（问题 4）

- Grammar 一次编译：现状每请求 Guard::begin 全量重编译 JSON→GBNF→Grammar::parse（guard.cpp:142，schema.cpp:847-928），无编译缓存。Grammar 是 shared_ptr<const> 不可变（grammar.hpp:47）→SESS_START 以 JSON 文本为 key 缓存编译结果（LRU），Guard::begin 加接受预编译结果的重载；每轮 thinking-phase 重放保留（guard.cpp:180-190，固有工作）。
- effort 单轮切换：Qwen4 现状把 effort 插为第 0 条 system（qwen4_encoding.py:209）→切换打碎 root。仓库已有休眠 effort_end 尾部机制（service_prompt.py:88-104）+ --tail-role-token（flags.toml:222，checkpoint 排除尾部 turn）三件套；Phase 3 serve 层启用后切换只重渲染尾部数 token。Phase 2 引擎侧以 SESS_STEP tail= 通用追加承载，验收用固定 off。
- SESS_INTERRUPT：复用窗口边界刹停（decode_loop.hpp:354 halted()，verify 窗口实测 4-7ms，docs/changelog/0.7.1.md:10）。补定向性：按 sess 原子标志（仿 bs[b].stop，commands.cpp:260），带 id 避免裸 STOP 跨请求陈旧竞态（request_parse.cpp:12）。decode 中刹停 cancelled=false→部分回复已提交进 live（request_finish.cpp:52-58，batch_round.cpp:474 注释明确意图），会话绑定/guard/handle 保留零改动。

## 6. 改动清单

引擎 C++（E:\basalt，分支 basalt2flow）：
| 文件 | 改动 |
|---|---|
| src/program/serve/protocol.cpp | reader SESS_FRAME 二进制分支（仿 GENT）；SESS_INTERRUPT 定向标志 |
| src/program/serve/commands.cpp | SESS_START/FRAME/STEP/USER/COMPACT/END 分发 |
| src/program/serve/state.hpp | Sess 结构：slot 钉住、pending x、grammar 缓存引用、stop 原子、root 锚点 |
| src/program/serve/session_request_read.cpp | sess_append：补喂 x + PrefillImageSpan 一趟读 |
| src/program/serve/request_prefill.cpp | sess 模式锚点抑制（仅 root） |
| src/program/serve/request_finish.cpp | sess 收尾保留 live/guard/handle，禁 idle expiry/park |
| src/program/serve/decode_loop.hpp | sess 定向 stop 检查 |
| src/program/grammar/guard.cpp + schema.cpp + grammar.hpp | 预编译重载 + JSON-key LRU 缓存 |
| src/models/qwen4exp/serve/vision.cpp | sess 编码→注入 helper；COMPACT vis 重置 |
| src/models/qwen4exp/serve/slots.cpp | COMPACT 组合（mount+丢非前缀+trim+vis 重置） |
| src/program/serve/session_engine.cpp | INFO sess=1 能力广告 |

serve Python（Phase 2 最小）：serve/engine/process_sess.py（新增 wire 驱动，二进制帧）。effort_end 方言渲染→Phase 3。

测试：tests/program/sess_stream_test.py（新增，cmake 门控，仿 split_vision_test Engine 驱动）：生命周期+不变量+中断+COMPACT+grammar 复用+零 media checkpoint 断言。500 帧 soak 放仓库外 .agent-workbench/tools/sess_soak.py（CONTRIBUTING：no run scripts shipped）。

flag 面：零新增引擎 flag（SESS 由命令激活；--tail-role-token 现成）。无需 gen.py。

## 7. 验收（问题 5）

- 零回归：GEN/GENI/ENC program 测试 + 2492 serve 单测。
- 500 帧连续（每 80 帧 COMPACT）：0 OOM、显存平稳（status+NVML 双口径）、帧 2-5 vs 45-50 vs 480-500 无漂移。
- 管道级延迟预算（估算→实测验证）：
  | 档位 | pipe | 预处理 | 编码 | 喂x | prefill | 解码 | 合计 | 目标 |
  |---|---|---|---|---|---|---|---|---|
  | 68 | 1 | 2 | 9 | 1 | ~14 | 25 | ~52ms | 45-65 |
  | 122 | 1 | 2 | 16 | 1 | ~26 | 25 | ~71ms | 55-75 |
  | 254 | 2 | 2 | 27 | 1 | ~33-52 | 25 | ~90-109ms | 70-95 |
  254 档上限紧，prefill 速率（纯追加无 checkpoint 恢复，预期 ≥5000t/s）是关键变量，M0 式实测先行。
- 中断：窗口 4-7ms + commit <15ms；插话后回复语义连贯（固定探针 prompt 验证）。
- 证据：SESS_DONE metrics + --draft-log + 引擎日志 sess 模式 media/turn checkpoint 计数=0。

## 8. 风险

- slot_embeddings→slot_read 内部是否触发 turn checkpoint：实现时首验，若有则 sess 模式抑制。
- 补喂 x 的 decode_window 与 DFlash2 draft 状态对齐（read_windows 已丢 pick，需验 draft ring）。
- COMPACT 仅 idle 允许，decode 中拒绝（简化时序）。
- grammar 缓存 LRU 上限防膨胀。
- v1 单会话钉 solo slot；与 batch 共存后续。
- 254 档目标上限紧，若 prefill 实测不足需查 chunk 粒度（prefill_chunk 最小块）。