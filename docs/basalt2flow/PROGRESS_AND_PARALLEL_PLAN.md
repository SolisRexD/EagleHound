# Basalt2Flow 当前进度总览与大规模并行开发规划

> 更新时间：2026-12-20（分支：`basalt2flow`）  
> 目标：基于 **Basalt + Qwen4-35B-A3B (NVFP4)** 在单张 RTX 5090 (32 GB) 上实现高频全双工流式视觉推理，并与 **EagleHound C++20 原生执行客户端** 闭环联动，完成桌面多场景验证后向无人设备 **OVON（Open-Vocabulary Object Navigation）** 迁移。

---

## 1. 仓库与版本基线（冻结快照）

| 仓库 | 分支 | HEAD | 说明 |
|---|---|---|---|
| **EagleHound** (`git@github.com:SolisRexD/EagleHound.git`) | `basalt2flow` | 见最新提交 | C++20 原生采集/控制客户端 + Python GUI/MuJoCo 仿真 + 全套场景 Profile + 文档与补丁归档 |
| **Basalt 推理引擎**（上游 `jesdga95/basalt` 基线 `68de86b`） | `basalt2flow` | `f58aa05`（领先上游 8 提交） | 完整补丁栈已导出至 [`docs/basalt2flow/basalt_patches/`](basalt_patches/)，可在任意机器一键 `git am` 复现 |
| **模型权重**（不入库） | — | `Qwen4-35B-A3B-NVFP4.basalt` | 34,384,266,513 字节，SHA256 `09bc931b1a7b8e2544fcc2b9d8c567f72e778fd4b4cbad0d7c21f7a74e3d07c0` |

### Basalt 8 提交补丁栈摘要（`68de86b..f58aa05`）
1. `85435e9`：`--vision resident` 引擎内常驻视觉塔（1.04 GiB 固定 VRAM，消除每帧借还专家槽位，编码延迟 80–100ms → 9–27ms）。
2. `c3bd274`：管道级 `SESS_START / FRAME / STEP / USER / COMPACT / INTERRUPT / END` 协议，取消逐帧 checkpoint，保留唯一 `root_anchor`，500 帧长跑显存有界、中断 5.5ms。
3. `548c2f7`：无外部依赖的 stdlib RFC6455 WebSocket 网关 `/v1/stream/session` 与 `effort_end` 尾部切换。
4. `7ed114d`：规范化 Grammar 包装、修复 UTF-8 字节偏移/截断与 `start max_new=1`。
5. `3450f62`：原生 Qwen4 双帧时空编码 `SESS_FRAME_PAIR`（`wpatch2` + `video_pad`）、user 角色帧封装与逐拍采样参数。
6. `49e0157`：活跃 `SESS` 跳过 `RAM_PARK`、reader 线程并行 CPU pre-patchify、1-step 提前 `prefetch`（与上一拍 decode 重叠）。
7. `cca5251`：动态 `effort`（`off ↔ low`）`<think>` prefill、`tool_start` 触发 prefetch、Turn-1 user framing。
8. `f58aa05`：修复 `SESS_COMPACT` 后缺少 `<|im_start|>user\n` 开头导致压缩后偏离角色的问题。

---

## 2. 实机性能基线（RTX 5090 32 GB，450W）

| 阶段 / 模式 | 输入规格 | 端到端 / 引擎耗时 | 解码速度 | 备注 |
|---|---|---|---|---|
| Phase 0 基线（HTTP + dynamic 视觉） | 68 / 122 / 254 vt | P50 `226 / 343 / 504 ms` | `~1250 tok/s` | 每帧借还视觉塔 80–100ms + 历史重发漂移 |
| Phase 1 常驻视觉塔（`--vision resident`） | 68 / 122 / 254 vt | P50 `161 / 236 / 288 ms` | `~1250 tok/s` | `media_ms` 降至 `9.1 / 15.9 / 26.7 ms`，专家 100% 驻留 VRAM |
| Phase 2 `SESS` 管道协议（500 帧 soak） | 68 / 122 / 254 vt | 引擎 P50 `66 / 78 / 101 ms` | `~1250 tok/s` | 每 80 帧自动 COMPACT，零 OOM，中断 `5.5 ms` |
| Phase 3+4 C++20 `eaglehound_flow` + `wpatch2` + `prefetch` | 480p（120 vt）GBNF Latch | **`62–95 ms`（`10.5–16.1 Hz`）** | `~950–1200 tok/s` | 单本地 Qwen4-35B 极限实测频率 |
| Phase 3+4 C++20 `eaglehound_flow` + `wpatch2` + `prefetch` | 672p（252 vt）GBNF Latch | **`89–122 ms`（`8.2–11.2 Hz`）** | `~900–1100 tok/s` | 含 DXGI 抓屏 + D3D11 缩放 + WIC JPEG + WS 往返 |

---

## 3. 已验证工程结论与路线收敛

1. **客户端必须原生化**：Python 截屏 + 序列化开销已通过 C++20 客户端（`native/src/`：DXGI Desktop Duplication + D3D11 三档 GPU 缩放 + WIC JPEG + WinHTTP WS + 500Hz `InputController`）彻底消除。
2. **高频动作平台游戏（空洞骑士 60fps 战斗/平台跳）边界结论**：
   - 未微调的 35B-A3B（3B 激活参数）零样本空间微操精度不足；
   - 外置 API 大脑（`qwen4-max`，即使关闭思考也需要 `~1.8s`）与本地小脑之间存在语义-时序脱节，暂不作为主路线。
3. **当前主路线（单本地 Qwen4-35B 全双工流式 + 通用 PC 执行原语）**：
   - 已补齐 3D 第一人称与桌面视频所需的 4 项鼠标底层原语：`mouse.hold / mb` 持续锁定、微步平滑 `rx/ry` 与平滑拖拽、`yaw/pitch` 连续角速度扫描、`MouseCalib` 标定结构与 `--calibrate-mouse` 工具。
   - 选定 4 个高频流式推理有明显优势、模型预训练先验充足、且与 OVON 直接衔接的测试任务：
     1. `profiles/bilibili_watch`（实时看视频 + 播控 + 平滑拖进度条 + 终端插话）
     2. `profiles/minecraft_nav`（3D 第一人称开放词汇导航/挖矿 —— **OVON 1:1 桌面预演**）
     3. `profiles/cs_range`（CS2 `-insecure` 离线靶场高频微步瞄准）
     4. `profiles/go_board`（1280p 围棋读盘与高精度落子）

---

## 4. 大规模并行开发拆解（模块所有权与无冲突边界）

为支持多 Agent / 多开发者并行推进且避免合并冲突，严格按目录划分 5 条并行开发轨道（Track），跨轨道仅通过冻结接口契约交互：

| 轨道 | 分支命名建议 | 独占目录边界 | 核心任务目标 | 冻结接口契约 |
|---|---|---|---|---|
| **Track A：Basalt 引擎加速** | `feat/basalt-phase4-dualstream` | `E:\basalt`（独立仓库/fork） | CUDA 双 stream 视觉编码与语言解码硬件重叠（冲亚 40ms）；帧 prefill 算子分析；`SESS` 多槽位/多路复用探索 | `/v1/stream/session` WS JSON + Binary 帧协议 |
| **Track B：C++20 原生身体与驱动** | `feat/native-body-*` | `native/src/`, `native/tests/` | 窗口/摄像头/RTSP/ROS2 图像采集后端；通用机器人底盘驱动（`cmd_vel` / 串口 / UDP）；录屏+动作轨迹二进制录制器（供回放与微调） | `Profile` TOML 配置 & `InputController` JSON 动作协议 |
| **Track C：场景 Profile 与提示词工程** | `feat/profile-<name>` | `profiles/<name>/`（单目录隔离） | 实机调优 `bilibili_watch`、`minecraft_nav`、`cs_range`、`go_board` 与新增 `ovon_robot` 的 `manual.md` / `schema.json` / `[mouse]` 参数 | 各 Profile 独立目录，零跨目录改动 |
| **Track D：评测、回放与微调数据管线** | `feat/eval-data-pipeline` | `tests/`, `.agent-workbench/tools/`, `docs/basalt2flow/benchmarks/` | 基于 `runs/native_*/transcript.jsonl` 的自动化指标统计、延迟分解可视化、人工演示键鼠/画面采集（SFT/VLA 数据格式） | `transcript.jsonl` 字段格式 |
| **Track E：Python 工作台与 MuJoCo OVON** | `feat/sim-ovon-flow` | `eaglehound/`, `sim/`, `tasks/` | 将 `BasaltFlowSession` 接入 `sim/mujoco` 连续相机 OVON 任务，完成“MC 桌面导航 → MuJoCo 仿真 OVON → 实机无人车/机器狗”统一评测 | `InferenceSession` 抽象基类（8 方法 + `compact`） |

### 并行开发硬性工程守则
1. **MSVC + Ninja 全量重编译红线（Windows 必读）**：VS2022 中文环境下 `/showIncludes` 输出 `注意: 包含文件:` 会导致 Ninja 增量构建漏编头文件结构体变更，引发 `0xC0000005` 崩溃。**只要修改了任何 `native/src/*.hpp`，必须清空 `native/build` 后重编译**：
   ```powershell
   Remove-Item -Recurse -Force E:\EagleHound\native\build
   cmd /c E:\EagleHound\native\build.cmd
   ```
2. **禁止入库项**：严禁提交模型权重（`*.basalt`）、实验日志（`runs/`）、构建产物（`native/build/`）以及任何 API Key / `.env` 凭证文件。
3. **GPU 共享卫生**：远端 5090 服务器按需查空闲卡后启动，实验结束必须终止 `basalt serve` 并用 `nvidia-smi` 确认显存归零释放。
4. **执行安全守则**：`--live-input` 默认关闭（影子模式）；开启实机控制必须配合 `--focus-guard` 与全局 `F12` 急停；CS2 仅允许 `-insecure` 启动并限离线本地靶场，严禁连接 VAC 在线服。
5. **验收门槛**：
   - `native/` 改动必须通过 `eaglehound_native_tests.exe` 全绿且 `/W4` 零警告；
   - `eaglehound/` 改动必须通过 `uv run pytest -m "not simulation"` 全绿；
   - `basalt` 改动必须通过 `serve/tests` 全套 + `sess_stream_test.py` + `gen.py --check`（在 Linux 容器内执行，避免 Windows CRLF 破坏哈希）。
