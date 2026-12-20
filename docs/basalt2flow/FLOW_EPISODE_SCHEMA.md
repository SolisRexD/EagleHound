# FlowEpisode v1：录制、转换与回放

一个目录是一段连续轨迹。公开数据转换、PC 录制、机器人 SDK 和视频清洗共用
[JSON Schema](../../eaglehound/recorder/flow_episode.schema.json)（Draft 2020-12）。
`$defs.meta` 校验元数据，`$defs.event` 校验每行事件，`$defs.index` 校验静图索引。
JSON 为 UTF-8，不带 BOM；JSONL 每行一个对象，不使用 NaN 或 Infinity。

## 快速验收

在仓库根目录运行，Python 3.12+；`ffprobe` 需在 PATH 中。校验只需额外安装
`jsonschema`，Python 录制与导出抽帧另需 `av`（含 libx264）和 `Pillow`。
`uv run --with` 不修改项目依赖声明。临时依赖实测 PyAV 19.1、Pillow 13。

```powershell
cd E:\EagleHound
$env:PATH = "D:\ffmpeg\bin;$env:PATH"
$ep = 'E:\Data\episodes\episode_001'
uv run --with jsonschema python -m eaglehound.recorder validate "$ep"
uv run --with jsonschema --with av --with pillow python -m eaglehound.recorder replay "$ep" --camera main --every 12 --limit 16 --out .\runs\qc_001 --require-aligned
uv run --with jsonschema --with av --with pillow python -m pytest -q tests/test_recorder.py
```

`validate_episode(path)` 成功返回计数与时间统计，异常表示不合格。CLI 失败退出码非零。
`validate` 检查 Schema、流声明、顺序、索引和尺寸；通过 ffprobe 检查视频编码、
视频包数和排序后的 PTS（按展示顺序，允许 B 帧；与事件误差上限 1 ms）。
它不是逐像素解码测试。`replay` 不向系统或机器人注入操作，不指定 `--out` 时只统计；
指定一个**不存在的**目录才导出 JPEG，按最近采样帧叠加动作与准星向量。
青色十字是画面中心，黄色是该帧累积相对位移，优先以 `counts_per_screen_x/y`
换算，无标定时一计数画一像素。这是输入示意，不是测得的世界坐标或物体轨迹。

## 目录和最小示例

```text
episode_001/
  meta.json
  events.jsonl
  video_main.mp4
  video_rear.mp4              可选，不同相机可异步、不同尺寸
  frames/index.jsonl          可选，按相机替代视频
  frames/gui.png
  audio/voice_0.wav           可选，SDK 的语音指令片段
```

`meta.json` 示例（所列顶层字段均必填，可增加来源、标定等扩展数据）：

```json
{
  "schema_version": "flow_episode_v1",
  "domain": "robot_ugv",
  "body_type": "differential_drive",
  "task_prompt": "向前移动",
  "fps": 24,
  "resolution": [640, 360],
  "streams": {"camera": ["main"], "audio": false, "action": true, "proprio": true},
  "mouse_calib": null,
  "source_url": "",
  "license": "",
  "quality_scores": {}
}
```

- `domain`：`pc_game | desktop | public_video | sim | robot_ugv | robot_quadruped | robot_uav`。
- `body_type`、`task_prompt`、`source_url`、`license` 为字符串，未知填空字符串。许可未知不代表允许训练或再分发。
- `fps` 为正的标称采样率；`resolution` 是主相机 `[宽, 高]`，均为正整数。
- `streams.camera` 是非空、不重复的相机 ID 数组，ID 用字母、数字、`_` 或 `-`。
  主相机为 `main`，没有 `main` 时取首项。其余三项是布尔值而不是流列表或 0/1。
  开启动作流不要求每段都发生动作；关闭时不得出现对应动作或本体事件。
- `mouse_calib` 为对象或 `null`。`quality_scores` 为对象；各来源的差分尺度、
  质量阈值不一定一致，混合训练前按来源归一化。

`events.jsonl` 示例：

```jsonl
{"type":"text","t_ms":0,"role":"user","text":"向前移动"}
{"type":"frame","t_ms":10,"camera_id":"main","frame_idx":0,"width":640,"height":360,"pts_ms":0,"diff_score":0}
{"type":"action","t_ms":18,"modality":"cmd_vel","payload":{"vx":0.3,"vy":0,"wz":0},"source":"policy"}
{"type":"proprio","t_ms":35,"state":{"odom":{"x":0.01},"imu":{"gyro":[0,0,0.01]}}}
{"type":"frame","t_ms":51.667,"camera_id":"main","frame_idx":1,"width":640,"height":360,"pts_ms":41.667,"diff_score":0.13}
{"type":"marker","t_ms":60,"tag":"goal_reached","note":""}
```

`t_ms` 为相对 Episode 起点的非负毫秒数，全局非递减，可同刻多事件。
各行须包含 `type`、`t_ms` 和下表对应字段：

| 类型 | 字段与约束 |
| --- | --- |
| `frame` | `camera_id`；`frame_idx` 每相机从 0 连续；`width, height` 正整数；`diff_score` 非负；`pts_ms` 为相对本相机视频起点的实际展示时间，严格递增。 |
| `action` | `modality`：`kbd_mouse / gamepad / cmd_vel / joint / high_level`；`payload` 对象；`source`：`human / policy / dagger_override`。 |
| `proprio` | `state` 对象，按设备存按键状态、里程计、IMU、位姿、电量等。 |
| `text` | `role`：`user / narrator / subtitle / asr / system`；`text` 字符串。字幕、模型描述不是已执行动作。 |
| `marker` | `tag`：`scene_cut / combat / stuck / goal_reached / human_takeover / keyframe`；必填字符串 `note`，可为空。 |

每个相机选择一种存储：短 GOP 的 H.264/HEVC `video_<camera_id>.mp4`（首帧 PTS 归零），
或 `frames/index.jsonl` 逐帧索引，对应文件在 `frames/` 下，路径相对 Episode 根目录。
例如静态 GUI 只需一张图片、一条同序号同 PTS 的 `frame` 事件和如下索引：

```jsonl
{"camera_id":"main","frame_idx":0,"path":"frames/gui.png","pts_ms":0}
```

## Windows 人工录制和在线 DAgger

先按 [原生构建说明](RUNBOOK.md) 编译，并确认 `D:\ffmpeg\bin\ffmpeg.exe` 可用。
窗口标题子串必须唯一。下面两个命令二选一；后者需要已可用的 Basalt WS 端点。

```powershell
cd E:\EagleHound
$env:NO_PROXY = '127.0.0.1,localhost,10.13.0.9'
.\native\build\eaglehound_flow.exe --record-only --window "Minecraft" --profile .\profiles\minecraft_nav --record-dir E:\Data\episodes --record-fps 24
.\native\build\eaglehound_flow.exe --record --window "Minecraft" --profile .\profiles\minecraft_nav --url ws://127.0.0.1:18093/v1/stream/session --record-dir E:\Data\episodes --record-fps 24
```

仅在自己获准录制的窗口使用，避免聊天、登录和私人信息。聚焦目标窗口后按 **F9**
开始，再按 **F9** 切段，**F10** 标注关键帧，**F12** 或失焦结束。采样 10–60 Hz，
默认 24 Hz；纯录制默认原尺寸，`--max-side 1024` 可限制长边。文件完成前为 `.partial`。
`minecraft_nav` 与 `cs_range` 只在匹配游戏进程中采集允许的操作键，其他窗口为鼠标模式。
纯录制不连服务。在线 `--record` 需要控制型 profile，以影子模式记录 `policy` 提案，
不注入系统；人工操作为 `dagger_override`，接管时标 `human_takeover`。两种模式均不与
`--live-input` 混用。原生视频为恒定帧率，迟到补帧见 `repeat` 与 `quality_scores`。

### 无语言轨迹回溯标注

CLI 只将配置名称写入 `profile`，不把通用配置简介当作操作者目标。没有人工任务的
`task_prompt` 默认为空。在本机已有 Basalt 服务（或指向自有实例的回环隧道）时：

```powershell
cd E:\FlowDataKit
uv run --frozen flowdata relabel "$ep" -o runs\hindsight\demo --vlm-url http://127.0.0.1:18093/v1/chat/completions --vlm-model relabel --windows 3 --max-images 6
```

将模型名改为服务实际别名。`relabel` 取动作变化、画面变化和接管附近的图像及真实动作，
另存一份轨迹，填入推断目标并插入带时间的 `text(role=narrator)`；执行证据不含影子提案。
输入不会被覆盖。已填写的任务不改写。用 `hindsight.json` 检查证据窗与来源；
这些文字是回顾性弱标签，不是操作者的自述，不能作为同一时刻策略可见的未来信息。

## Python SDK

用 `uv run --with jsonschema --with av --with pillow python your_script.py` 运行。
SDK 只接受调用方主动提供的数据，不自动打开摄像头、麦克风或控制器。

```python
from eaglehound.recorder import RobotStreamRecorder, validate_episode

path = "runs/demo_ugv_01"
with RobotStreamRecorder(path, domain="robot_ugv", body_type="ugv", fps=24) as recorder:
    recorder.text("向前移动", t_ms=0)
    recorder.frame(bytes(640 * 360 * 3), 640, 360, t_ms=10)
    recorder.frame(bytes(320 * 180 * 3), 320, 180, camera_id="rear", t_ms=12)
    recorder.cmd_vel(0.3, 0, 0, source="policy", t_ms=18)
    recorder.proprio({"odom": {"x": 0.01}, "imu": {"gyro": [0, 0, 0.01]}}, t_ms=35)
    recorder.voice("停", t_ms=45)
    recorder.frame(bytes(640 * 360 * 3), 640, 360, t_ms=51.667)
    recorder.marker("goal_reached", t_ms=60)
print(validate_episode(path))
```

帧输入是行优先的紧密 RGB24。各相机独立编码 H.264，按采集时刻写可变间隔 PTS，
相机内须按时间提交并保持尺寸；不同相机和动作可乱序，关闭时按时间稳定排序。
已有目录不覆盖。省略 `t_ms` 时使用 `perf_counter_ns()`，在本机 Python 3.12 下对应
QueryPerformanceCounter。外部相机与里程计必须先映射到同一个单调时间基准。
`cmd_vel` 中 `vx, vy` 建议用 m/s，`wz` 用 rad/s，坐标系与单位由来源记录。
`voice` 接受已识别的文本，还可传 `pcm_s16le`（单声道、默认 16 kHz）与 `sample_rate`，
此时写 WAV 并在 `role=asr` 文本中关联相对 `audio_path`，`t_ms` 指语音起点。

异步插件可用 `await recorder.consume(source)`；`source` 是异步迭代器，每包是 `type`
加同名方法的关键字参数，例如 `{"type":"proprio","state":{"battery":0.95},"t_ms":90}`。
可用 `asyncio.gather` 并行接入多个源。底层 `EpisodeWriter` 拷贝样本、在有界队列中
异步编码与暂存事件，默认队列深度 16；满时立即抛 `BufferError`，不会悄悄丢样。
务必用 `with` 或 `close()` 收尾，后台错误会传播；无 `meta.json` 的目录不是完成品。

## 对齐指标与测量边界

- `max_pts_error_ms` 比较事件 PTS 和媒体实测 PTS。`max_clock_drift_ms` 比较
  `t_ms - 该相机首帧 t_ms` 和媒体 PTS。图片序列只有索引时间，不能独立测媒体时钟。
- `max_nearest_frame_ms` 为动作到最近采集帧的最大绝对时间差。
  `action_to_video_upper_bound_ms` 将同一帧投影到媒体时间，加上实测最大 PTS 误差。
  `audio_start_offset_ms` 是内嵌音轨与画面起点差，不代表整段唇音同步精度。
- `--require-aligned` 要求至少两帧且上述可测偏差都小于 `1000 / fps`；
  缺少动作或内嵌音轨时相应指标为 `null`，不能据此证明该流已对齐。
  `gaps_over_1_5_frames` 另报过长采样间隔，不以相同画面冒充有效动态帧。

**本机计时实测，输入为合成内容**：Windows Python 3.12，1024×576，定时 24 Hz
向 SDK 送 120 张运动图与 120 条模拟动作（计划延后 12 ms）。真实 H.264 编码落盘、
ffprobe 校验并抽 5 帧。入队 P50/P95 0.071/0.180 ms，最近动作距离 P95/最大
12.658/13.683 ms，最大媒体时钟偏差约 0.0005 ms，采样间隔超过 1.5 帧次数为 0。
另有 24 帧合成视频 + AAC 测试，人工注入 85 ms 时钟跳变时严格检查拒绝。
切段时还要检查末尾动作：若末帧采样比其 PTS 晚 15 ms，动作再晚 30 ms，
两项单看都不足一帧，但合计已超出 24 Hz 视频的一帧；回放检查会拒绝这一片段。
以上不是实机键鼠、麦克风、显示器或机器人传感器的物理链路延迟测量。
