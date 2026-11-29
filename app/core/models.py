from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional
from uuid import uuid4

from .event_identity import PROVENANCE_CANDIDATE, infer_provenance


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
    replay_tape_id: str = ""


@dataclass(frozen=True)
class ReplayState:
    """A small, stable snapshot of iRacing's replay telemetry."""

    frame: int
    frame_end: int
    session_time: float
    session_num: int
    is_playing: bool
    camera_car_idx: int = -1
    tape_id: str = ""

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
    description: str = ""
    severity: Optional[str] = None
    car_idx: Optional[int] = None
    include: bool = True
    frame: Optional[int] = None
    session_num: Optional[int] = None
    source: str = "Telemetry heuristic"
    provenance: str = ""
    replay_tape_id: str = ""
    # Legacy fallback only: producers pass the stable tape/frame/kind id.
    event_id: str = field(default_factory=lambda: uuid4().hex)
    recording_status: str = "Pending"
    output_path: Optional[str] = None
    driver_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    # Overlay fields. ``driver_name`` is kept for older manifests and for the
    # camera's driver; ``driver_names`` holds the names burned into a clip.
    driver_names: list[str] = field(default_factory=list)
    overlay_title: str = ""
    lead_changes: list[LeadChange] = field(default_factory=list)
    # A near-miss can involve a second car; iRacing only reports one camera car.
    car_idx_b: Optional[int] = None
    # Set when the user edits the Drivers cell, including when they clear it.
    # An explicit empty list must not be reseeded from the camera/driver map.
    drivers_edited: bool = False

    def __post_init__(self) -> None:
        if not self.provenance:
            self.provenance = infer_provenance(self.kind, self.source)
        # Severity belongs to Candidates alone. Legacy rows that carried
        # "Official"/"Info" in this slot are honest without rewriting fixtures:
        # their provenance is inferred above and their severity is dropped.
        if self.provenance != PROVENANCE_CANDIDATE:
            self.severity = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.provenance != PROVENANCE_CANDIDATE:
            data.pop("severity", None)
        return data


def replay_order_key(event: Incident) -> tuple[int, int]:
    """Replay position used to keep Events in replay order.

    Events are expected to be discovered in replay order, but a scan can
    finish after another one has already added later Events (for example,
    adding the race start after finding telemetry Candidates). Ordering by
    Session and frame keeps those late arrivals in their true position.
    Events without a frame (saved by the pre-frame MVP) fall back to a
    frame derived from session time, matching the recorder's seek logic.
    An unknown Session is treated as session 0 rather than sorted ahead of
    every known Session. The review table and the recorder share this key so
    they cannot drift apart.
    """

    session = int(event.session_num or 0)
    frame = (max(0, int(event.frame)) if event.frame is not None
             else max(0, round(event.time * 60)))
    return session, frame


@dataclass
class StandingRow:
    car_idx: int
    position: int
    driver_name: str
    gap_seconds: float = 0.0


@dataclass
class StandingSnapshot:
    frame: int
    replay_time: float
    rows: list[StandingRow] = field(default_factory=list)


@dataclass
class LeadChange:
    frame: int
    replay_time: float
    new_leader_idx: int
    previous_leader_idx: Optional[int] = None
    snapshot: Optional[StandingSnapshot] = None


@dataclass
class ClipOverlay:
    clip_path: str
    start_frame: int
    end_frame: int
    intro_seconds: float = 0.0
    # Survives the combine step rewriting Incident.output_path, so the renderer
    # can still find the incident that owns this clip.
    incident_event_id: str = ""
    driver_names: list[str] = field(default_factory=list)
    lead_changes: list[LeadChange] = field(default_factory=list)
    standing_snapshots: list[StandingSnapshot] = field(default_factory=list)


@dataclass
class RenderPlan:
    track_name: str
    event_name: str
    intro_path: Optional[str]
    clips: list[ClipOverlay] = field(default_factory=list)
    ffmpeg_version: str = ""
    created_at: str = ""
