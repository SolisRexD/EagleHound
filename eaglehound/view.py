"""Optional first-person monitor. No inspector, map, target coordinates or score."""

import asyncio
import json
import tkinter as tk
from io import BytesIO

from PIL import Image, ImageTk

from .model import Reply


class View:
    def __init__(self, task, manual=False):
        self.root = tk.Tk()
        self.root.title("EagleHound · 第一人称")
        self.root.configure(bg="#10232e")
        self.root.resizable(False, False)
        self.keys = set()
        self.brake = self.closed = False
        self.manual = manual
        self.root.bind("<KeyPress>", self._press)
        self.root.bind("<KeyRelease>", lambda e: self.keys.discard(e.keysym.lower()))
        self.root.bind("<FocusOut>", lambda e: self.keys.clear())
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        self._label(task, 13, "#f3f7fa")
        self.image = tk.Label(self.root, bd=0)
        self.image.pack()
        self.status = self._label("", 11, "#76e2ca")
        controls = "WASD 平移 · Q/E 转向 · F 找到 · X 失败\n" if manual else ""
        self._label(controls + "空格 暂停当前动作 · Esc 结束实验", 10, "#c1cfdb")

    def _label(self, text, size, color):
        label = tk.Label(
            self.root,
            text=text,
            bg="#10232e",
            fg=color,
            wraplength=680,
            font=("Microsoft YaHei UI", size),
            pady=8,
        )
        label.pack()
        return label

    def _quit(self):
        self.closed = True

    def _press(self, event):
        key = event.keysym.lower()
        if key == "escape":
            self._quit()
        elif key == "space":
            self.brake = True
            self.keys.clear()
        else:
            self.keys.add(key)

    def update(self, obs, phase, elapsed):
        if getattr(self, "_previous", None) != obs.rgb_png:
            self._previous = obs.rgb_png
            frame = Image.open(BytesIO(obs.rgb_png)).resize((720, 540))
            self.photo = ImageTk.PhotoImage(frame)
            self.image.configure(image=self.photo)
        if phase == "deciding":
            self.brake = False
        state = {
            "start": "开始",
            "moving": "运动中",
            "paused": "已暂停",
            "deciding": "等待键盘" if self.manual else "模型请求中",
        }[phase]
        self.status.configure(text=f"{state}     ·     #{obs.frame_id}     ·     {elapsed:.1f} s")
        self.root.update()
        if self.closed:
            raise KeyboardInterrupt

    def close(self):
        self.root.destroy()


class Keyboard:
    name = "human"

    def __init__(self, view):
        self.view = view

    async def decide(self, instructions, context, images, timeout):
        moves = {
            "w": (0.15, 0, 0),
            "s": (-0.15, 0, 0),
            "a": (0, 0.15, 0),
            "d": (0, -0.15, 0),
            "q": (0, 0, 0.3),
            "e": (0, 0, -0.3),
        }
        while True:
            keys = self.view.keys
            for key in ("f", "x"):
                if key in keys:
                    action = {
                        "action": "finish",
                        "result": "found" if key == "f" else "failed",
                        "reason": "operator declaration",
                    }
                    return Reply(json.dumps(action), self.name)
            for key, (x, y, yaw) in moves.items():
                if key in keys:
                    point = {"x": x, "y": y, "z": 0, "yaw": yaw}
                    return Reply(
                        json.dumps({"action": "trajectory", "waypoints": [point]}), self.name
                    )
            await asyncio.sleep(0.01)
