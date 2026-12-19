# Phase 0 基线报告（basalt + Qwen4-35B-A3B NVFP4）

## 元数据

- revision: 68de86b1ae0928fcad28008041fa18249d3fe882
- branch: basalt2flow (zero source change)
- serve_command: bin/basalt serve Qwen4-35B-A3B-NVFP4.basalt --gpu 5 --kv int8 --ple-io ram --max-context 32768 --vision dynamic --media-cache --port 8093
- gpu_uuid: GPU-a2f81331-c520-dec0-03ed-ae915bfa2dee
- gpu_power_limit: 450 W
- driver: 590.48.01
- gpu_memory: 32607 MiB
- expert_placement: ram-experts=5.3GB, cuda5=19.1GiB
- load: 35.3GiB in 324.9s
- context: 32768
- kv: int8
- ple_io: ram
- vision: dynamic
- media_cache: True
- drafter: DFlash2 (default)
- frames_per_tier: 50
- warmup_excluded: 3
- frame_source: real Windows desktop capture @10Hz with moving cursor

## 分辨率标定（依据真实请求 prompt_tokens 差值）

| 目标 tokens | 实际 tokens | max_side | 分辨率 |
|---|---|---|---|
| 64 | 68 | 224 | 224x126 |
| 128 | 122 | 480 | 480x270 |
| 256 | 254 | 672 | 672x378 |

- 文本基底 prompt_tokens: 78
- INFO media_cache=1: 服务端消费不落日志，已功能验证（见缓存探针节）
- 引擎 ENC OK 行数: 0（dynamic 引擎内编码无 sidecar ENC OK，属预期）；标定依据=prompt_tokens 差值

## 稳态分段延迟（剔除前 3 帧 warmup，帧 4-50）

### 64 tokens/帧

| 阶段 | P50 | P95 | P99 |
|---|---|---|---|
| 视觉编码 media_ms | 77.6 | 79.9 | 109.6 |
| Prefill 秒(含Checkpoint) | 0.1 | 0.1 | 0.2 |
| 客户端 TTFT ms | 193.4 | 248.0 | 525.4 |
| 客户端总闭环 ms | 226.0 | 284.0 | 720.8 |
| 解码 tok/s | 1272.3 | 1319.3 | 1322.8 |
| DFlash2 接受率 % | 100 | 100 | 100 |

- 冷启动: cold_frame_1 total=702.9ms; cold_frame_2 total=116.5ms; cold_frame_3 total=237.7ms
- JSON 合规: 50/50
- 缓存失配重算帧: 无
- reused 命中率(min/mean): 0.9949 / 0.9994

### 128 tokens/帧

| 阶段 | P50 | P95 | P99 |
|---|---|---|---|
| 视觉编码 media_ms | 87.0 | 93.8 | 104.5 |
| Prefill 秒(含Checkpoint) | 0.1 | 0.1 | 0.5 |
| 客户端 TTFT ms | 312.8 | 425.4 | 755.1 |
| 客户端总闭环 ms | 342.8 | 453.5 | 784.9 |
| 解码 tok/s | 1202.3 | 1250.0 | 1253.8 |
| DFlash2 接受率 % | 100 | 100 | 100 |

- 冷启动: cold_frame_1 total=427.3ms; cold_frame_2 total=214.4ms; cold_frame_3 total=249.0ms
- JSON 合规: 50/50
- 缓存失配重算帧: 无
- reused 命中率(min/mean): 0.9959 / 0.9995

### 256 tokens/帧

| 阶段 | P50 | P95 | P99 |
|---|---|---|---|
| 视觉编码 media_ms | 100.5 | 124.5 | 604.8 |
| Prefill 秒(含Checkpoint) | 0.1 | 0.2 | 0.5 |
| 客户端 TTFT ms | 473.7 | 773.3 | 1137.7 |
| 客户端总闭环 ms | 503.9 | 802.6 | 1168.8 |
| 解码 tok/s | 1299.4 | 1321.8 | 1345.0 |
| DFlash2 接受率 % | 100 | 100 | 100 |

- 冷启动: cold_frame_1 total=466.8ms; cold_frame_2 total=850.3ms; cold_frame_3 total=795.1ms
- JSON 合规: 50/50
- 缓存失配重算帧: 无
- reused 命中率(min/mean): 0.9974 / 0.9997

## 历史累积漂移对比（总闭环 ms P50 / Prefill s / media_ms）

| 档位 | 帧2-5 | 帧25 | 帧45-50 |
|---|---|---|---|
| 64 | 196.1 / 0.1 / 76.5 | 281.2 / 0.1 / 109.6 | 208.6 / 0.1 / 2.8 |
| 128 | 221.0 / 0.1 / 83.5 | 371.9 / 0.1 / 91.2 | 426.1 / 0.1 / 92.5 |
| 256 | 795.1 / 0.1 / 97.5 | 490.5 / 0.1 / 111.0 | 663.2 / 0.1 / 113.2 |

## 媒体缓存功能验证（全新帧双发探针）

- 第1次发送全新帧: total=386.0ms, media_ms=109.2（冷编码）
- 第2次发送同一帧: total=120.8ms, media_ms=0.8（缓存命中，塌缩 136 倍）
- 说明: 引擎 INFO media_cache=1 事实由服务端消费、不落日志（serve/engine/process_run.py:101）；ENCM 注册要求 engine.info.media_cache==1（serve/engine/vision.py:824）。全新帧冷编码→同帧命中塌缩即为缓存生效的功能证据。
- 50 帧续话全程 reused 命中率 99.5%-99.97%，三档均无缓存失配重算帧。

## 异常点

- tier128 后期延迟漂移 >20%: 帧2-5 221.0ms -> 帧45-50 426.1ms（历史累积：上传+解析+检查点恢复随帧数增长，真实瓶颈）
- 光标轨迹周期 25 帧导致帧 26-50 像素重复：tier64 后段 media_ms≈2.8ms 为缓存命中，tier64 漂移表后段失真（tier128/256 未命中，原因待查）
- tier256 cold_frame_2/3=850/795ms 高于 cold_frame_1=466.8ms，疑视觉 arena 首分配+专家缓存预热叠加
- P99 尖峰: tier64 总闭环 720.8ms、tier256 media_ms 604.8ms，偶发停滞疑专家换出/PCIe 回填，Phase 1 常驻视觉塔目标消除
