"""Public, engine-independent data and execution boundary."""

from dataclasses import dataclass
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class Waypoint(Record):
    """Metres, radians. All points refer to the same observation-time body frame."""

    x: float
    y: float
    z: float
    yaw: float


class Trajectory(Record):
    action: Literal["trajectory"]
    waypoints: tuple[Waypoint, ...] = Field(min_length=1)


class Finish(Record):
    action: Literal["finish"]
    result: Literal["found", "failed"]
    reason: str = Field(min_length=1)


Decision = Annotated[Trajectory | Finish, Field(discriminator="action")]
parse_decision = TypeAdapter(Decision).validate_json


class Capabilities(Record):
    description: str
    max_waypoints: int = Field(gt=0)
    max_path_m: float = Field(gt=0)
    allows_vertical_motion: bool
    provides_odometry: bool = False


class State(Record):
    odometry: Waypoint | None = None
    motion: Literal["idle", "moving", "stopped"]


@dataclass(frozen=True)
class Observation:
    frame_id: int
    state: State
    rgb_png: bytes


class Feedback(Record):
    status: Literal["completed", "reobserve", "blocked", "rejected", "interrupted"]
    reason: str
    # None means unmeasured. An empty tuple means no segment executed.
    actual: tuple[Waypoint, ...] | None = None


class Environment(Protocol):
    def capabilities(self) -> Capabilities: ...
    def get_state(self) -> State: ...
    def observe(self) -> Observation: ...
    def execute(self, trajectory: Trajectory, *, frame_id: int) -> Feedback: ...
    def stop(self) -> None: ...


class LiveEnvironment(Environment, Protocol):
    """One clock owner. A pending action is finite and can be cancelled, never queued."""

    def start_motion(
        self, trajectory: Trajectory, *, frame_id: int, tick_s: float
    ) -> Feedback | None: ...
    def advance(self) -> Feedback | None: ...
    def cancel_motion(self) -> Feedback: ...
