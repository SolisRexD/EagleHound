# 双 CUDA Stream 与送帧时机 · 2026-12-20

**结论：需要同时改引擎和客户端。** 在单张 RTX 5090、450 W 上，短动作如果等首个 token 才发下一帧，120 vt 的中位完成间隔反而从 71.18 增到 73.44 ms。将下一帧的准备移到本轮 prefill 中段后，同一时机下双流相对串行引擎的 P50 为 68.12 → 61.27 ms（120 vt）、87.00 → 77.65 ms（252 vt）。没有达到 40 ms。提前取帧可能增加画面年龄；这里测的是吞吐和完成间隔，不是画面出现到动作生效的时间。

## 实现边界

- Basalt：`SESS_STEP` 仅在常驻、单会话槽 0、非 batch、引擎内视觉时开放一个预取槽。stdin reader 只投递数据，常驻工作线程做图像解码、patchify、视觉编码和哈希。复用现有非阻塞 CUDA stream、cuBLAS 和视觉 arena；没有第二份塔、第二张卡或 CUDA kernel 变更。
- 命令线程在离开 STEP 前收拢已投递的作业。图像、M-RoPE 位置及 token 只在原序的 FRAME 命令处入会话；失败也在 FRAME 处报告。动态视觉或错过窗口时同步执行。协议、模型权重、采样器不变。`encode_ms` 现在包括 CPU 图像处理，可能与前一轮重叠，不能再和旧版 reader 已预处理的数字直接比较或与 pp/dec 相加。
- EagleHound：短输出、双帧、无 planner、effort off 时，从 `frame_ok` 起按上轮 pp 的一半定时，最长 40 ms，唤醒时选最新帧。上轮解码长于 pp、没有有效历史等情况仍等首个增量或工具事件。单槽，人工插话、压缩、水位和计划轮优先。`frame_ack_ms` 记录上一轮结束到本轮图像确认的间隔，JPEG 统计按确认切换。

## 引擎 ABBA

A = Basalt `f58aa052cf538fcf1d96ed2970de36e339ac001a`，B = 该版本加 `src/program/serve/{protocol.cpp,session_request.cpp,session_runtime.hpp,state.hpp}` 工作树。隔离 Linux Release 构建，CUDA 13.0，GPU 5（PCI A0:00.0），450 W。每次重新启动进程，同一 SHA256 校验过的 Qwen4-35B-A3B NVFP4 pack 内存副本。启动日志均显示 10,240 / 10,240 专家槽、resident 1024（864 + 202 MiB）。设备全命中图不会逐次上报 hits/lookups；以启动驻留、弹性调整不减槽和 offloaded=0 核对，不用 0/0 计算命中率。

每项按相同顺序读取 49 张既有录屏图，JPEG 85，相邻两帧配对为 48 轮；每项前 3 轮只用于一致性。墙钟为两次 `SESS_DONE` 之间的间隔，含管道和引擎，不含预先生成 JPEG 或网络。下表为 **P50 / P95 ms**（P95 取排序后最近下标）。前四次在首 token 发送；后四次在 STEP 发出后等上轮 pp 的一半，最多 40 ms，首轮仍用首 token。

| 顺序 | 120 vt Latch | 252 vt Latch | 120 vt 描述 | 解码 tok/s（同序） |
| --- | ---: | ---: | ---: | ---: |
| A1 | 74.08 / 83.98 | 107.93 / 120.13 | 80.35 / 97.12 | 901 / 973 / 1166 |
| B1 | 73.00 / 78.83 | 100.44 / 698.32 | 79.97 / 86.47 | 982 / 951 / 1075 |
| B2 | 74.02 / 82.42 | 97.21 / 110.71 | 81.61 / 107.22 | 976 / 983 / 1064 |
| A2 | 70.19 / 74.83 | 102.68 / 121.41 | 80.05 / 86.92 | 982 / 987 / 1178 |
| A3 | 66.30 / 74.02 | 85.64 / 100.19 | 80.14 / 82.39 | 985 / 954 / 1179 |
| B3 | 61.38 / 65.37 | 77.87 / 81.90 | 75.25 / 83.29 | 976 / 953 / 1159 |
| B4 | 61.26 / 66.70 | 77.59 / 83.03 | 75.24 / 85.48 | 987 / 980 / 1174 |
| A4 | 70.37 / 105.00 | 88.66 / 120.98 | 82.33 / 108.50 | 943 / 910 / 1134 |

- B3+B4 各档合并 90 轮：61.27 / 66.64、77.65 / 83.03、75.24 / 85.48 ms。三档每轮完整 token 序列 SHA256 均与 A1 一致（每次 144/144，合计 2,981 token/次）。B1 的 252 vt 有 4 次 pp 超过 600 ms，最高 1,282.9 ms；没有专家溢出证据，具体原因未定。A4 也有尾部波动，不以最好一轮外推。
- 独立 CUPTI 并发 kernel 记录：每种触发时机各 3×7 轮、221,804 条记录，未报告丢失。排除启动和每组首帧，将视觉流活跃区间与其它计算流活跃区间分别取并集，交集时长除以视觉活跃时长。首 token → 中段：120 Latch 66.3% → 76.7%，252 Latch 15.9% → 63.0%，120 描述 81.2% → 76.3%。这是硬件时间交集，不是等比例加速，也不保证只与 decode 重叠。中段采样的 prefill 主流中 `mul_mat_q` 占约 463 / 828 ms；没有改算子。性能表均未开 CUPTI。
- B2 另跑 500 轮（首 token 策略，复用历史画面加唯一移动标记，不等于 500 张独立实景）。每 80 轮 COMPACT，共 6 次，零 OOM，最高位置 12,339，50 轮一次显存采样 22,934–23,362 MiB。剔除前三轮 78.21 / 96.06 ms；第 2–5、45–50、480–500 轮 P50 分别 72.11、81.87、73.47 ms。之后 ENC、GENI、GEN 均返回有效输出。
- 标准 `basalt-bench -t struct` 冷启动 ABBA，450 W，全部生成 7,230 token、971 窗，接受率 93.4%。工具输出 1325.8 / 1323.7 / 1336.5 / 1336.5 tok/s；`draft.log` 各窗 pre+verify+post 均值 5.542 / 5.592 / 5.558 / 5.557 ms，对应 180.4 / 178.8 / 179.9 / 179.9 窗/s。第三次 engine 自报 1332.7 tok/s，与工具相差约 0.3%。没有证据表明纯文本解码本身变快。

## 原生客户端与 MuJoCo

固定 B 引擎、450 W，Windows 原生客户端经 SSH 隧道到 WS。客户端 A 为新增窗口支持、仍在首个输出事件预取的构建，B 增加中段调度。`hollow_knight_dual` 仅用本地 Latch，外部大脑环境变量置空，没有真实输入，合成图 672×352（**231 vt**），每 8 轮压缩。每次 104 轮全部完成，去掉前三轮，各客户端合并 202 轮；按 `native_metrics.py` 线性插值。

| 客户端 | 每次 wall P50 / P95 ms（按 ABBA 编号） | 合并 P50 / P95 | 平均完成频率 | >200 ms |
| --- | --- | ---: | ---: | ---: |
| A | A1 99.32 / 676.81，A2 98.25 / 120.47 | 98.77 / 137.49 | 8.25 Hz | 8 |
| B | B1 80.11 / 122.46，B2 79.98 / 126.38 | 80.08 / 123.62 | 11.03 Hz | 2 |

B 的 frame_ack P50/P95 为 0.76 / 25.71 ms。A1 的 pp P95 为 609.7 ms，B 仍有单轮 512.74 ms；另一次 48 轮探索跑 B 达到 920.15 ms 而该轮 pp/dec 仅 69.4/14.8 ms，说明慢轮不全是 prefill。**不能宣称尾延迟已解决。** 这里不是实际游玩，也未实测窗口遮挡和多显示器。

四个 Profile 走真实模型 + 合成帧：Minecraft 6、离线靶场 5、视频 5、围棋修正后 4 轮全部 stop。围棋原先 low 把 JSON 放进 reasoning 通道，已统一为 off + think=false。模型看到无棋盘矩形后返回说明且不落子。上述结果只覆盖协议和同类输入的响应，不代表任务准确率。

真实 MuJoCo 默认找箱任务：首次 8 轮触发步数上限；补充受阻后回退、转向的通用提示后，第二次 16 轮、19.06 秒，途中 8 次 continue、7 次 pause、5 次运动结束撤销。模型报告找到右侧桌下红箱，私有可见占比 10.27%，中心距离 **1.72 m > 1.20 m**，`success=false`。能看到目标不代表距离达标；没有向模型传入私有测量。脚本回环通过只验证闭环。

## 复现与证据

在 Basalt 构建根目录运行，先核对空卡，设置 `GPU_UUID`、`PACK`、`EH`、`FRAMES`（含 `tier_128` 和 `tier_256` 下各 49 张以上的 `frame_*.png`）。两份引擎放在同一构建的 `bin` 下以解析同一专家 profile。每次只运行一个引擎。脚本要求 Basalt 的 Python 测试环境和 Pillow。

```bash
export CUDA_VISIBLE_DEVICES="$GPU_UUID"
python "$EH/.agent-workbench/tools/dualstream_bench.py" bin/basalt "$PACK" "$FRAMES" \
  "$EH/profiles/hollow_knight_dual/schema.json" run.json --gpu-uuid "$GPU_UUID" --mid-prefill
bin/basalt-bench --model "$PACK" --engine bin/basalt -t struct --logs struct-logs -- \
  --gpu 0 --kv int8 --ple-io ram --vision-resident 1024
```

首 token 对照去掉 `--mid-prefill`，B2 追加 `--soak`。引擎参数为 `--serve --gpu 0 --kv int8 --max-context 32768 --vision-resident 1024 --grammar on --prompt-cache-root 64 --ple-io ram --tail-role-token 8678 --reproducible`，STEP temperature=0，max_new=64。客户端参数为 `--profile profiles/hollow_knight_dual --synthetic 104 --max-side 672 --no-gamepad`。基准使用相同历史图像集，未附个人录屏。

本机原始证据位于不入库的 `.agent-workbench/verification/p4_evidence.tar.gz`（SHA256 `bf2cc6ce7b078d0ed8239891945324761607dfe9a338d0a61ad304e2f39a0d9e`），含引擎逐轮 token 摘要、耗时、标准测试日志和脚本。客户端原始记录为同目录 `ws_{A1,B1,B2,A2}/transcript.jsonl`，仿真判分在 `p4_ovon/*/private/434.json`。二进制 SHA256：

```text
Basalt A c5736ac103d9c522438c9350d28fe0b95b8237b8b0899b1e105592c78ce622ed
Basalt B 020c7f345a885a82445e5ccb2b5f296a3f5f0a08f7e146a774d817c836d39e8c
Native A 182595e488c2857b0c7b887b97d67b77202eb7fefb409b5a2cd639a54371777d
Native B 6949604ee8995bc1271f2102914f56cb1c68fed1a808413cdbd9e9a42f9c048a
```

Linux flags 检查通过，SESS 测试含错误双帧后恢复、中断 5.4 ms 及合法新 JSON。serve 首轮 2,504 通过、19 跳过、1 失败，失败的 `test_an_admission_gives_way_too` 缺少预期的 YIELD 日志，原样单独重跑通过，未宣称一次全绿。EagleHound 117 项常规、17 项仿真通过，MSVC /W4 全量编译零警告，原生测试通过。
