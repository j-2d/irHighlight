from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional
from uuid import uuid4


@dataclass
class TelemetrySample:
    replay_time: float
    frame: int
    frame_end: int
    player_car_idx: int
    player_incidents: int
    player_track_surface: int
    speed_mps: float
    yaw_rate: float
    lat_accel: float
    long_accel: float
    car_track_surfaces: list[int]
    car_lap_dist_pct: list[float]
    replay_session_num: int = 0
    is_replay_playing: bool = False


@dataclass(frozen=True)
class ReplayState:
    """A small, stable snapshot of iRacing's replay telemetry."""

    frame: int
    frame_end: int
    session_time: float
    session_num: int
    is_playing: bool
    camera_car_idx: int = -1

    @property
    def total_frames(self) -> int:
        """Number of frames in the current replay tape, when known."""
        return max(0, self.frame + self.frame_end)

    @property
    def has_replay(self) -> bool:
        # At the beginning of a loaded replay frame is normally zero, while
        # frame_end is the number of frames remaining on the tape.
        return self.frame > 0 or self.frame_end > 0


@dataclass
class Incident:
    time: float
    kind: str
    severity: str
    description: str
    car_idx: Optional[int] = None
    include: bool = True
    frame: Optional[int] = None
    session_num: Optional[int] = None
    source: str = "Telemetry heuristic"
    event_id: str = field(default_factory=lambda: uuid4().hex)
    recording_status: str = "Pending"
    output_path: Optional[str] = None
    driver_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)
