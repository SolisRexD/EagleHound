# Phase 1 A/B 对比（ABBA：D1 R1 R2 D2，50 唯一帧 x 3 档，GPU1 450W）

## 稳态分段（剔除前 3 帧；D=D1+D2 合并，R=R1+R2 合并）

| 档位 | 模式 | media_ms P50/P95/P99 | 总闭环 P50/P95 | 解码 tok/s P50 | DFlash2 acc |
|---|---|---|---|---|---|
| 64 | dynamic | 80.1/85.1/148.7 | 232.1/287.4 | 1295.9 | 100% |
| 64 | resident | 9.1/10.5/453.4 | 161.4/486.4 | 1295.9 | 100% |
| 128 | dynamic | 87.2/99.6/653.2 | 304.8/371.4 | 1242.7 | 92% |
| 128 | resident | 15.9/19.2/85.3 | 236.4/313.5 | 1245.1 | 92% |
| 256 | dynamic | 98.9/103.8/1032.5 | 359.7/462.0 | 1221.6 | 100% |
| 256 | resident | 26.7/30.6/33.2 | 288.4/377.2 | 1221.6 | 100% |

## 专家驻留与显存（每轮引擎日志 + nvidia-smi）

- D1: experts live in VRAM 16.9 GiB (100%), peer GPU 0.0 GiB (0%), RAM 0.0 GiB (0%), file (SSD) 0.0 GiB (0%); 16.9 GiB in all
  - expert cache auto: 27.74 GiB free, 544 MiB reserved (+0 MiB for the draft head, +344 MiB for what the start loads after, +61 MiB for the first requests) -> 10240 slots
  - nvidia-smi: 21880 MiB,1 %,248.416 W
- R1: experts live in VRAM 16.9 GiB (100%), peer GPU 0.0 GiB (0%), RAM 0.0 GiB (0%), file (SSD) 0.0 GiB (0%); 16.9 GiB in all
  - expert cache auto: 26.70 GiB free, 544 MiB reserved (+0 MiB for the draft head, +344 MiB for what the start loads after, +61 MiB for the first requests) -> 10240 slots
  - nvidia-smi: 22948 MiB,65 %,201.554 W
- R2: experts live in VRAM 16.9 GiB (100%), peer GPU 0.0 GiB (0%), RAM 0.0 GiB (0%), file (SSD) 0.0 GiB (0%); 16.9 GiB in all
  - expert cache auto: 26.70 GiB free, 544 MiB reserved (+0 MiB for the draft head, +344 MiB for what the start loads after, +61 MiB for the first requests) -> 10240 slots
  - nvidia-smi: 22948 MiB,0 %,235.619 W
- D2: experts live in VRAM 16.9 GiB (100%), peer GPU 0.0 GiB (0%), RAM 0.0 GiB (0%), file (SSD) 0.0 GiB (0%); 16.9 GiB in all
  - expert cache auto: 27.74 GiB free, 544 MiB reserved (+0 MiB for the draft head, +344 MiB for what the start loads after, +61 MiB for the first requests) -> 10240 slots
  - nvidia-smi: 21880 MiB,82 %,222.949 W

## 历史漂移（总闭环 P50：帧2-5 -> 帧45-50）

- tier64 dynamic: 204.4 -> 255.8 ms
- tier64 resident: 156.1 -> 182.4 ms
- tier128 dynamic: 236.5 -> 361.5 ms
- tier128 resident: 161.4 -> 305.2 ms
- tier256 dynamic: 248.1 -> 455.1 ms
- tier256 resident: 182.3 -> 353.9 ms

## greedy 逐 token 一致性

- D1 vs R1: GREEDY IDENTICAL (3 frames, 189 tokens) (exit 0)
- D2 vs R2: GREEDY IDENTICAL (3 frames, 189 tokens) (exit 0)
