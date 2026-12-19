# Phase 3 设计：serve WebSocket 流式网关 + EagleHound 实时画面理解

基于两路源码调研（basalt serve / EagleHound），结论带 file:line。分支：两仓库均 basalt2flow（EagleHound 前期未提交改动已承接到新分支）。

## 1. WS 网关（E:\basalt\serve）

### 1.1 承载选型：stdlib RFC6455，零新依赖
- 现状：ThreadingHTTPServer（handler.py:869，每连接一线程）+ BaseHTTPRequestHandler 组合 mixin（handler.py:150），protocol_version=HTTP/1.0，timeout=60s，disable_nagle 已开。依赖无 websockets/wsproto/aiohttp（pyproject.toml:7，uv.lock 全名单核实）。
- 不引 websockets：asyncio 栈与同步线程模型不匹配；加依赖须 uv lock 更新否则 --locked 构建全失败。stdlib 握手+帧码 ~200 行，无供应链成本。
- 新增 serve/ws.py：握手（hashlib.sha1+base64 算 Sec-WebSocket-Accept）、帧解析/序列化（FIN/opcode/mask/len，客户端帧必须 mask，text 0x1/binary 0x2/close 0x8/ping 0x9/pong 0xA）。
- 插入点：do_GET 开头（handler.py:400 后）检查 /v1/stream/session + Upgrade:websocket → 手写 b"HTTP/1.1 101 Switching Protocols\r\n..." 原始字节（HTTP/1.0 的 send_response 会打错版本）→ connection.settimeout(None)（解除 60s 砍连接）→ close_connection=True（防 handle_one_request 再读）→ 会话循环接管该线程。rfile 的 _Deadline 包装头读后已置 None，无干扰。
- /v1/realtime 现为 501（NOT_IMPLEMENTED_FAMILIES handler.py:50）；新路由 /v1/stream/session 不冲突，不动 501。

### 1.2 线协议（Text 控制 + Binary 帧，禁 Base64/PNG 膨胀）
client→server text JSON：
- {"type":"start","system":...,"tools":[...],"grammar":{...},"effort":"off","max_new":48}
- {"type":"frame","fmt":"rgb|jpeg","w":...,"h":...,"text":"<闭合文本>","bytes":N} 随后一帧 Binary（N 字节原始 RGB/JPEG）
- {"type":"step","max_new":...,"effort":"off|low"} / {"type":"user","text":...} / {"type":"interrupt"} / {"type":"compact","summary":...} / {"type":"end"}
server→client text JSON：
- ready{root_len} / frame_ok{pos,vis_tokens,encode_ms} / text_delta{text,turn_id} / reasoning_delta / tool_call{name,arguments,call_id} / turn_finished{finish,metrics{pp_ms,dec_ms,tok_s,acc,prompt_tokens}} / user_ok / compact_ok{root_len,pos} / error{message}
- 帧载荷走 Binary opcode，RGB 直供（引擎内 BMP 包装）或 JPEG（stb 解码），零 Base64。

### 1.3 桥接与互斥（关键缺口先补）
- SessClient 现状直读 stdout（process_sess.py:30）与 ProcessEngine pump 线程（process_run.py:91 read_output）抢流——必须先改：SessClient 构造接受 readline 适配器，从 run.lines 队列取行（SESS_* 行天然落 lines；仿 EngineSolo lines.get+wake，process_solo.py:88-120）。test_sess_client 的 FakeStdout 同步适配。
- 新增 serve/stream.py（StreamSession）：do_GET 握手后运行；整个 WS 会话期间持 svc.fifo（service_core.py:326）+ Router turn（防换模型/卸载）；solo 引擎限定（batch 下 SESS 与 slot 并发语义未定义，明确拒绝）。其他 HTTP 请求会话期间排队（专用流式后端的预期行为）。
- 输出流水线复用不重写：Detokenizer(tok, svc.marks)（util/text.py:66，增量 UTF-8+控制 token marks）→ dialect.parser_for_prompt（Qwen4Parser by_id，qwen4.py:104）→ StopMatcher 裁剪 → parser.feed/finish（output_parser.py:638/811）→ Event（tool_calls.py:13）映射 WS JSON。与 SSE 同一语义。
- SESS_INTERRUPT 带外：另一线程直接 interrupt()（wlock 写原子；引擎 reader_ 独立线程收行置 sess_stop，decode_loop 窗口边界刹停）✓ 已验证 5.5ms。

### 1.4 effort_end 尾部渲染（off/low 单轮切换不打碎 root）
- 机制：尾部 effort system turn + 引擎 --tail-role-token（request_prefill.cpp:59-66 把 turn_at 退到尾部 turn 之前 → root/turn checkpoint 不含 effort 尾部）。test_server.py:770-785 已验证切换时历史全复用。
- qwen4 现状两处闸：Service.effort_end=False 无接线（service_core.py:339）；Qwen4.effort_turn=""（qwen4.py:132）；且 qwen4 走 segmented encoder 路径绕过 render_prompt 的 effort_end 分支（service_prompt.py:115-117）。
- Phase 3 改动（最小爆炸半径，SESS 路径优先）：
  1. qwen4_encoding.py：effort_at_end 参数——跳过 msgs[0] effort 插入（:210-212），在 generation prompt 前追加尾部 system 段（REASONING_INSTRUCTIONS 文本，off 无尾部 turn 仅预填闭合空 think）。
  2. qwen4.py：effort_turn 格式串 + render_spans 透传 effort_at_end。
  3. service_prompt.py：segmented 分支感知 effort_end 透传。
  4. 接线：stream 网关默认 effort_end=True（SESS 路径）；HTTP 默认行为不变（零回归）；模型 entry engine flags 加 --tail-role-token <system role token id>。
- SESS 切换流程：STEP effort=low → 网关渲染尾部 effort turn 文本经 SESS_USER 追加 → SESS_STEP；off→low→off 只重渲染尾部数 token，root_anchor 恒定。

### 1.5 basalt 侧改动清单
| 文件 | 改动 |
|---|---|
| serve/ws.py（新） | RFC6455 握手+帧码 |
| serve/stream.py（新） | StreamSession：WS↔SessClient 桥、fifo/Router 持有、Detokenizer+Parser 流水线、effort 尾部渲染、metrics |
| serve/handler.py | do_GET upgrade 插入点 |
| serve/engine/process_sess.py | readline 适配器（run.lines 队列），构造签名调整 |
| serve/models/qwen4_encoding.py | effort_at_end 尾部段渲染 |
| serve/models/qwen4.py | effort_turn + render_spans 透传 |
| serve/service_prompt.py | segmented effort_end 透传 |
| serve/service_core.py / config.py | effort_end 接线（stream 默认开） |
| serve/tests/test_stream_gateway.py（新） | 裸 socket 握手+二进制帧+SESS 桥（MockEngine 脚本化 SESS 行）+effort 切换复用 |
| serve/tests/test_sess_client.py | 适配新构造 |

## 2. EagleHound 适配（零回归 HTTP/WS/离线测试）

### 2.1 BasaltFlowSession（eaglehound/agent_app/basalt_flow.py 新）
- 实现 InferenceSession 全 8 方法（inference.py:41，含 HTTP 缺失的 commit_observation）+ compact(summary) 钩子。
- 结构镜像 websocket.py：websockets 客户端（realtime extra）+ 后台 _read_loop + asyncio.Queue 事件 + None 哨兵 + turn_id 单调递增/cancel 作废水位 + transport 注入参数（测试）。
- 映射：start→WS start（observer system prompt+tools+grammar）；push_observation→缓冲最新帧；commit_observation→发 frame(binary)+step；push_user_message→interrupt(若 turn 活跃)+user+step 重答；cancel_turn→interrupt+turn_id++；compact→compact 消息；events：text_delta→TextDelta、tool_call→ToolCallRequest、turn_finished→TurnFinished、error→SessionError。
- 自动 compact：会话内帧计数 ≥ compact_every（默认 80）或 metrics.prompt_tokens ≥ 水位 → 客户端滚动摘要（近期 text_delta 拼接截断，无额外模型调用）→ compact。Agent 无感知。
- Latest-Frame-Wins：push_observation 单槽覆盖（旧帧丢弃）；commit 取最新。帧变化过滤：sha256 exact-dup 跳过（可配开关）。

### 2.2 驱动与观察模式
- runtime.py：Agent.observe 加可选 commit_on_observation（构造参数，默认 False）——BasaltFlow 设 True；HTTP/WS 路径零影响。其余 Agent 机制（取消/插话/过期防线）零改动复用。
- ObserverBody（body.py 或 observer.py 新）：tools()=()、observe()=asyncio.to_thread(capturer.capture)→Observation、call_tool→success=False、cancel no-op。空 tools → 无 ToolCallRequest，Agent 全机制复用。
- 帧源（capture()->bytes 单方法协议）：WindowsScreenCapturer 现成；VideoCapturer 新（ffmpeg subprocess image2pipe PNG，D:\ffmpeg\bin\ffmpeg.exe 8.0.1 已确认；PNG 序列目录零依赖备选）。
- gui.py：run_gui 加 basalt_url/video_path/compact_every 参数 + env（EAGLEHOUND_BASALT_URL/EAGLEHOUND_VIDEO_PATH）；observer 模式组装 BasaltFlowSession+ObserverBody；聊天/插话/事件/画面面板全复用（AgentApp 已支持注入）。

### 2.3 EagleHound 改动清单
| 文件 | 改动 |
|---|---|
| eaglehound/agent_app/basalt_flow.py（新） | BasaltFlowSession + 自动 compact + LFW |
| eaglehound/agent_app/observer.py（新） | ObserverBody + VideoCapturer（ffmpeg/PNG 序列） |
| eaglehound/agent_app/runtime.py | observe 可选 commit（默认关） |
| eaglehound/agent_app/gui.py | run_gui observer 模式组装 + env |
| tests/test_basalt_flow.py（新） | websockets 回环脚本化服务器：帧二进制格式/compact 触发/插话打断/过期丢弃 |
| tests/test_observer.py（新） | ObserverBody/VideoCapturer 离线（FakeCapture 范式） |

## 3. 分支与分工
- E:\basalt basalt2flow（Phase1 85435e9 + Phase2 c3bd274 已提交）；E:\EagleHound basalt2flow（已建，前期改动承接，未提交保留待审）。
- 串行：先 basalt 网关（含 SessClient 适配）→ EagleHound 适配 → 联调。网关测试用 MockEngine 离线先行，EagleHound 回环测试并行无依赖。

## 4. 验收
- basalt：serve/tests 全套（2496+）+ test_stream_gateway 全绿；GEN/GENI/ENC 零回归。
- EagleHound：uv run pytest -m "not simulation"（52+新增）全绿。
- 5090 实机 E2E：≥200 真实动态帧（屏幕流含运动或 ffmpeg 视频），compact_every=80 → ≥2 次自动 compact；中途人工插话打断；汇报 WS 端到端 P50/P95、中断响应、画面理解与插话回答样本。
- 证据：测试输出 + E2E 日志/样本 JSON + 延迟表。

## 5. 风险
- SessClient lines 队列适配是联调前置硬缺口（pump 抢流），先补先测。
- WS 会话独占 fifo：其他 HTTP 请求排队——专用后端可接受，文档明示。
- qwen4 segmented effort_end 透传需 encoder 测试覆盖（off/low 尾部格式 + 复用断言仿 test_server.py:770）。
- ffmpeg 视频源依赖系统二进制（已确认），PNG 序列兜底。
- 自动 compact 摘要质量：客户端拼接摘要粗糙，验收看理解连贯性；模型化摘要留 Phase 4。