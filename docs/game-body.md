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

- `WindowsScreenCapturer` 通过窗口标题截取主屏幕上的窗口区域，返回 BMP 字节。
- `WindowsInputDriver` 通过 Win32 `SendInput` 发送键盘和鼠标事件。
- 动作有最大持续时间，到期自动松键；取消或关闭时调用 `release_all`。
- `GameBody` 的截图和输入依赖 `ScreenCapturer` / `InputDriver` 协议，因此可以用 Fake 后端离线测试。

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
