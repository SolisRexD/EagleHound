"""Synchronous kinematic ground robot. MuJoCo supplies cameras and contact tests."""

import itertools
import json
import math
from io import BytesIO
from pathlib import Path

import mujoco as mj
import numpy as np
from PIL import Image, ImageDraw

from eaglehound.core import Capabilities, Feedback, Observation, State, Trajectory, Waypoint
from eaglehound.experiment import Measurement

ROOT = Path(__file__).parent


def png(image: Image.Image) -> bytes:
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def relative(pose, origin) -> Waypoint:
    x, y, angle = pose
    ox, oy, yaw = origin
    c, s = math.cos(yaw), math.sin(yaw)
    return Waypoint(
        x=c * (x - ox) + s * (y - oy),
        y=c * (y - oy) - s * (x - ox),
        z=0,
        yaw=math.remainder(angle - yaw, math.tau),
    )


class Room:
    def __init__(
        self,
        *,
        odometry: bool = True,
        reobserve_m: float | None = None,
        reobserve_deg: float | None = None,
    ):
        self.config = json.loads((ROOT / "room.json").read_text(encoding="utf8"))
        self.scene = ROOT / self.config["scene"]
        caps = self.config["capabilities"]
        caps["provides_odometry"] = odometry
        caps["description"] += (
            "里程计以任务起点为原点。"
            if odometry
            else "无里程计，不提供实际位移或朝向测量。只能确认动作执行状态，请根据新图核对变化。"
        )
        limits = []
        for value, name, unit in ((reobserve_m, "行程", "米"), (reobserve_deg, "转角", "度")):
            if value is not None:
                if not math.isfinite(value) or value <= 0:
                    raise ValueError("Observation intervals must be positive and finite")
                limits.append(f"{name} {value:g} {unit}")
        self._travel = reobserve_m if reobserve_m is not None else math.inf
        self._rotation = math.radians(reobserve_deg) if reobserve_deg is not None else math.inf
        if limits:
            self.config["reobserve"] = {"metres": reobserve_m, "degrees": reobserve_deg}
            caps["description"] += (
                f"单次动作累计达到{' 或 '.join(limits)}时停下重新观测。"
                "若返回 reobserve，轨迹仅执行了一部分，剩余部分作废，请按新图重新决策。"
            )
        self._caps = Capabilities.model_validate(caps)
        self._model = mj.MjModel.from_xml_path(str(self.scene))
        self._data = mj.MjData(self._model)
        self._start = tuple(self.config["start"])
        self._pose = self._start
        self._track = [self._pose]
        self._serial = 0
        self._active_frame = None
        self._stopped = False
        if not self._place(self._start):
            raise ValueError("Start pose overlaps scene geometry")
        self._renderer = mj.Renderer(
            self._model, height=self.config["height"], width=self.config["width"]
        )

    def close(self):
        self._renderer.close()

    def _place(self, pose) -> bool:
        x, y, yaw = pose
        self._data.qpos[:] = [x, y, 0.26, math.cos(yaw / 2), 0, 0, math.sin(yaw / 2)]
        mj.mj_forward(self._model, self._data)
        return self._data.ncon == 0

    def capabilities(self) -> Capabilities:
        return self._caps

    def get_state(self) -> State:
        return State(
            odometry=relative(self._pose, self._start) if self._caps.provides_odometry else None,
            motion="stopped" if self._stopped else "idle",
        )

    def observe(self) -> Observation:
        self._renderer.update_scene(self._data, camera="front")
        rgb = self._renderer.render()
        self._serial += 1
        self._active_frame = self._serial
        return Observation(self._serial, self.get_state(), png(Image.fromarray(rgb)))

    def stop(self) -> None:
        self._stopped = True
        self._active_frame = None

    def execute(self, trajectory: Trajectory, *, frame_id: int) -> Feedback:
        def reject(reason):
            return Feedback(status="rejected", reason=reason, actual=())

        if self._stopped:
            return reject("stopped")
        if self._active_frame is None or frame_id != self._active_frame:
            return reject("stale observation")
        self._active_frame = None
        points = trajectory.waypoints
        if len(points) > self._caps.max_waypoints:
            return reject("too many waypoints")
        if any(p.z != 0 or abs(p.yaw) > math.pi for p in points):
            return reject("requires z=0 and yaw in [-pi,pi]")
        xy = [(0, 0)] + [(p.x, p.y) for p in points]
        length = sum(math.dist(a, b) for a, b in itertools.pairwise(xy))
        if length > self._caps.max_path_m:
            return reject("path too long")

        origin = self._pose
        ox, oy, heading = origin
        c, s = math.cos(heading), math.sin(heading)
        actual = []

        def outcome(status, reason):
            measured = tuple(actual) if self._caps.provides_odometry else None
            return Feedback(status=status, reason=reason, actual=measured)

        travel, rotation = self._travel, self._rotation
        for index, p in enumerate(points):
            start = self._pose
            dx = ox + c * p.x - s * p.y - start[0]
            dy = oy + s * p.x + c * p.y - start[1]
            turn = math.remainder(heading + p.yaw - start[2], math.tau)
            # Validate the full request above. Only stop the simulation along its valid prefix.
            length = math.hypot(dx, dy)
            fraction = min(
                1.0, travel / length if length else 1, rotation / abs(turn) if turn else 1
            )
            # Clip exactly, but don't label a rounded endpoint (e.g. 1.0472 rad for 60°)
            # as unfinished when only micrometres or microradians remain.
            partial = max(length, abs(turn)) * (1 - fraction) > 1e-5
            dx, dy, turn = dx * fraction, dy * fraction, turn * fraction
            travel -= length * fraction
            rotation -= abs(turn)
            # The only moving collision shape is circular. Sample translations at <= 2.5 cm.
            steps = max(1, math.ceil(math.hypot(dx, dy) / self.config["step_m"]))
            for i in range(1, steps + 1):
                if self._stopped:
                    actual.append(relative(self._pose, origin))
                    return outcome("interrupted", "stopped")
                t = i / steps
                candidate = (start[0] + t * dx, start[1] + t * dy, start[2] + t * turn)
                if not self._place(candidate):
                    self._place(self._pose)
                    self._track.append(self._pose)
                    actual.append(relative(self._pose, origin))
                    return outcome("blocked", "obstacle")
                self._pose = candidate
            actual.append(relative(self._pose, origin))
            self._track.append(self._pose)
            at_limit = travel <= 1e-9 or rotation <= 1e-9
            if partial or (at_limit and index + 1 < len(points)):
                return outcome("reobserve", "observation interval")
        return outcome("completed", "")


class Inspector:
    """Experiment-only view. Never passed to the model."""

    def __init__(self, room: Room):
        self.room = room

    def trajectory(self) -> list[Waypoint]:
        return [relative(pose, self.room._start) for pose in self.room._track]

    def measure(self, frame_id: int, target: str) -> Measurement:
        room = self.room
        if frame_id != room._active_frame:
            raise ValueError("Cannot grade a stale observation")
        renderer = room._renderer
        renderer.update_scene(room._data, camera="front")
        renderer.enable_segmentation_rendering()
        try:
            ids = renderer.render()
        finally:
            renderer.disable_segmentation_rendering()
        obj = room._model.geom(target)
        mask = (ids[:, :, 0] == obj.id) & (ids[:, :, 1] == mj.mjtObj.mjOBJ_GEOM)
        distance = math.dist(room._pose[:2], room._data.geom_xpos[obj.id, :2])
        return Measurement(distance_m=distance, visible_fraction=float(np.mean(mask)))

    def overview(self) -> bytes:
        room = self.room
        room._renderer.update_scene(room._data, camera="overhead")
        image = Image.fromarray(room._renderer.render())
        camera = room._model.camera("overhead")
        scale = image.height / (2 * camera.pos[2] * math.tan(math.radians(camera.fovy[0]) / 2))
        points = [
            (image.width / 2 + x * scale, image.height / 2 - y * scale)
            for x, y, _ in [*room._track, room._pose]
        ]
        draw = ImageDraw.Draw(image)
        draw.line(points, fill="#13cecd", width=3)
        draw.circle(points[0], 4, fill="#13cecd")
        return png(image)
