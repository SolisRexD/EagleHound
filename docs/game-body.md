# Hollow Knight Body 原型

`eaglehound.agent_app.game_body` 将桌面游戏接入统一的 `Body` 协议：Agent 只看到逻辑键名和工具调用，不需要知道具体键位或 Win32 细节。

## 运行方式

真实 Windows 后端使用标准库 `ctypes`，不新增强制依赖：

```python
from eaglehound.agent_app.game_body import HollowKnightBody, WindowsInputDriver, WindowsScreenCapturer

body = HollowKnightBody(
    WindowsScreenCapturer(window_title="Hollow Knight"),
    WindowsInputDriver(),
)
```

- `WindowsScreenCapturer` 通过窗口标题截取窗口区域，默认返回 PNG（`image_format="bmp"` 可切回 BMP）。标题先精确匹配，失败后按子串枚举可见窗口，因此不绑死某个游戏。`window_title=None` 截取整个主屏幕。
- `WindowsInputDriver` 通过 Win32 `SendInput` 发送键盘和鼠标事件。
- 动作有最大持续时间，到期自动松键；取消或关闭时调用 `release_all`。
- `GameBody` 的截图和输入依赖 `ScreenCapturer` / `InputDriver` 协议，因此可以用 Fake 后端离线测试。
- 通用桌面键位见 `DEFAULT_DESKTOP_KEYS`（方向键、WASD、空格、回车等）；空洞骑士默认键位仍是 `DEFAULT_HOLLOW_KNIGHT_KEYS`。

## GUI 直连真实身体

```powershell
$env:EAGLEHOUND_WS_URL = "ws://127.0.0.1:18092/v1/realtime?duplex=1&model=minicpm-o-4_5"
$env:EAGLEHOUND_MODEL = "minicpm-o-4_5"
$env:EAGLEHOUND_WINDOW_TITLE = "Hollow Knight"   # 省略则截全屏
$env:EAGLEHOUND_KEYMAP = "path\to\keymap.json"   # 可选，改键只换映射
uv run python -m eaglehound.agent_app
```

WebSocket 后端默认 200ms 观察间隔（约 5Hz）；HTTP 后端仍为 1s。动作执行使用真实键盘，请先把目标窗口置前。

## 键位映射

默认映射只是启动原型，必须按当前游戏设置确认。模型使用 `left`、`right`、`jump`、`attack` 等逻辑名；如果游戏改了按键，只替换映射：

```python
body = HollowKnightBody(
    capturer,
    input_driver,
    keymap={"left": "a", "right": "d", "jump": "space", "attack": "x"},
)
```

也可以从 JSON 加载：

```json
{"left": "left", "right": "right", "jump": "z", "attack": "x"}
```

```python
from eaglehound.agent_app.game_body import KeyMap
body = HollowKnightBody(capturer, input_driver, keymap=KeyMap.from_json("hollow-knight.json"))
```

## 工具

- `press_key`: 按一个逻辑键并保持有限时长。
- `hold_keys`: 同时保持多个逻辑键。
- `mouse_move` / `mouse_click`: 桌面鼠标输入。
- `release_all`: 立即释放 Body 当前持有的输入。

当前实现是屏幕级原型：它不能读取游戏内部状态，也没有验证角色生命值、碰撞或目标完成情况；窗口被遮挡时 `BitBlt` 截图可能包含遮挡内容。真实游戏运行前应先用短时 `press_key` 验证窗口焦点、键位和截图内容。

## 验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_game_body.py
```

测试只使用 Fake 屏幕和输入驱动，不会真的操作鼠标键盘，也不会启动游戏。

## 顺序动作

`run_action_sequence` 是一个普通 Body 工具，不是第二套反应系统。它在同一个动作锁内顺序执行有限个 `press_key`/`hold_keys` 步骤：

```json
{
  "actions": [
    {"tool": "press_key", "arguments": {"key": "right", "duration": 0.12}},
    {"tool": "press_key", "arguments": {"key": "jump", "duration": 0.08}}
  ]
}
```

序列最多 32 步；任一步失败，后续步骤不执行。`cancel_current_action()` 会取消整个序列，释放当前按键，并且不会继续执行后续步骤。新的独立动作在序列运行期间会被拒绝，避免输入交错。
