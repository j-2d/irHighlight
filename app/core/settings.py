from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def _documents_dir() -> Path:
    profile = Path(os.environ.get("USERPROFILE", Path.home()))
    onedrive_documents = profile / "OneDrive" / "Documents"
    return onedrive_documents if onedrive_documents.is_dir() else profile / "Documents"


def default_video_dir() -> Path:
    return _documents_dir() / "iRacing" / "videos"


def legacy_video_dir() -> Path:
    """The old non-OneDrive default, kept only to migrate saved settings."""

    return Path(os.environ.get("USERPROFILE", Path.home())) / "Documents" / "iRacing" / "videos"


def default_output_dir() -> Path:
    return Path(os.environ.get("USERPROFILE", Path.home())) / "OneDrive" / "Videos" / "irHighlights"


# Per-kind Candidate thresholds. Short keys match the ``filters`` keys so a
# saved settings file can describe a source and its limit together.
DEFAULT_CANDIDATE_THRESHOLDS: dict[str, float | int] = {
    "player_incident": 1,
    "offtrack": 1,
    "spin": 1.15,
    "near_miss": 0.00035,
}

# Labels for the Candidate kinds that discovery can produce. The keys are the
# same short keys as the thresholds above, so a kind removed from discovery
# cannot leave a stale Event type option in the review drawer.
CANDIDATE_KIND_LABELS: dict[str, str] = {
    "player_incident": "Player incident count",
    "spin": "Spin",
    "offtrack": "Off-track",
    "near_miss": "Near-miss candidate",
}

_NON_CANDIDATE_EVENT_TYPES: tuple[tuple[str, str], ...] = (
    ("race_start", "Race start"),
    ("replay_marker", "Replay markers"),
)


def event_type_options() -> tuple[tuple[str, str], ...]:
    """Return the Event type filters in their review-toolbar order.

    Candidate options follow ``DEFAULT_CANDIDATE_THRESHOLDS``, the same source
    list the detector uses, so removing a Candidate kind removes its filter.
    """

    keys = set(DEFAULT_CANDIDATE_THRESHOLDS)
    candidates = [
        (key, label) for key, label in CANDIDATE_KIND_LABELS.items() if key in keys
    ]
    candidates.extend(
        (key, key.replace("_", " ").title())
        for key in DEFAULT_CANDIDATE_THRESHOLDS
        if key not in CANDIDATE_KIND_LABELS
    )
    return _NON_CANDIDATE_EVENT_TYPES + tuple(candidates)


def default_event_type_filters() -> dict[str, bool]:
    """Defaults for each Event type option; only Near-miss starts disabled."""

    return {
        key: key != "near_miss" for key, _label in event_type_options()
    }

CANDIDATE_THRESHOLD_LIMITS: dict[str, tuple[float | int, float | int]] = {
    "player_incident": (1, 50),
    "offtrack": (1, 20),
    "spin": (0.1, 10.0),
    "near_miss": (0.000001, 0.01),
}

CANDIDATE_THRESHOLD_INTEGER_KEYS: set[str] = {"player_incident", "offtrack"}


def same_path(first: Path | str, second: Path | str) -> bool:
    """Compare paths case-insensitively on Windows without requiring existence."""

    try:
        return Path(first).expanduser().resolve() == Path(second).expanduser().resolve()
    except OSError:
        return os.path.normcase(os.path.abspath(str(first))) == os.path.normcase(
            os.path.abspath(str(second))
        )


def migrate_legacy_video_dir(value: str) -> str:
    """Move a saved pre-OneDrive default to the current Documents folder.

    Existing settings files keep the path they were saved with, so the
    OneDrive-aware default alone does not help anyone who already ran an older
    build. Only the exact old default is migrated; a custom folder is left
    alone. The OneDrive Documents parent is the signal (same as the default),
    not the iRacing/videos child, which may not exist on a fresh install.
    """

    current = default_video_dir()
    legacy = legacy_video_dir()
    if (
        same_path(value, legacy)
        and not same_path(current, legacy)
        and _documents_dir().is_dir()
    ):
        return str(current)
    return value


def resolve_camera_group_number(
    groups: list[dict[str, object]], name: str, fallback: int
) -> int:
    """Resolve a saved camera group name against iRacing's CameraInfo groups.

    Group numbers vary by car and track, so a name is the only stable way to
    request the same view across sessions. Keep the numeric fallback when the
    name is absent or the group is not available in the current session.
    """

    target = str(name or "").strip().casefold()
    if target:
        for group in groups:
            if str(group.get("name") or "").strip().casefold() != target:
                continue
            try:
                return max(1, int(group.get("group_num", 0)))
            except (TypeError, ValueError):
                continue
    try:
        return max(1, int(fallback))
    except (TypeError, ValueError):
        return 1


@dataclass
class AppSettings:
    """User-editable settings persisted outside the application install folder."""

    pre_roll: float = 4.0
    post_roll: float = 2.0
    output_dir: str = field(default_factory=lambda: str(default_output_dir()))
    video_dir: str = field(default_factory=lambda: str(default_video_dir()))
    auto_camera: bool = True
    camera_group: int = 1
    camera_group_name: str = "Chase"
    camera_index: int = 0
    race_start_enabled: bool = True
    race_start_auto_detect: bool = True
    race_start_camera_group: int = 1
    race_start_camera_index: int = 0
    race_start_corner_mode: str = "heuristic"
    race_start_handoff: str = "incident_auto_shot"
    race_start_search_seconds: float = 90.0

    # Overlay settings. Old settings files simply take these defaults. The
    # existing ``pre_roll`` means replay seconds before an incident; the title
    # sequence is called "intro"/preroll to keep the two distinct.
    event_name: str = ""
    overlay_enabled: bool = True
    intro_seconds: float = 5.0
    broll_enabled: bool = True
    broll_camera_group: int = 1
    broll_camera_index: int = 0
    broll_start_frame: int = 0
    broll_seconds: float = 5.0
    # Shifts the event/track cues inside the rendered intro (not the B-roll
    # capture itself); the renderer clamps them to the intro length.
    broll_time_offset: float = 0.0
    leaderboard_enabled: bool = True
    leaderboard_rows: int = 5
    overlay_font_family: str = "Arial"
    overlay_fonts_dir: str = ""
    overlay_time_offset: float = 0.0
    overlay_width: int = 0
    overlay_height: int = 0
    overlay_fps: int = 0

    filters: dict[str, bool] = field(default_factory=default_event_type_filters)
    # Session scope for Replay marker scans and optional Candidate scans.
    # "current" selects the current Replay Session; "all" selects all;
    # "custom" restores scan_session_nums against currently available sessions.
    scan_sessions_mode: str = "current"
    scan_session_nums: list[int] = field(default_factory=list)
    # Opt-in limits for each Candidate kind; every AppSettings() gets its own
    # copy so editing one instance cannot change another's defaults.
    candidate_thresholds: dict[str, float | int] = field(
        default_factory=lambda: DEFAULT_CANDIDATE_THRESHOLDS.copy()
    )

    # Persisted view state for the inline Advanced Options strips. Both start
    # collapsed so older settings files open with the compact layout.
    candidate_advanced_expanded: bool = False
    overlay_advanced_expanded: bool = False

    # Review-table autoscroll follows the latest Event activity by default.
    autoscroll_enabled: bool = True
    # Driver filters. Only exclusions are saved; every other driver in the
    # loaded replay is included. An exclusion is keyed by the car index and the
    # driver name iRacing reported for it, so a reused index cannot exclude a
    # different driver.
    excluded_drivers: list[dict[str, Any]] = field(default_factory=list)
    # Opt-in row visibility: off means every Event stays listed.
    hide_excluded: bool = False
    # Persisted view state for the review toolbar drawers. Both start collapsed
    # so older settings files open with the compact layout.
    event_types_expanded: bool = False
    drivers_expanded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "AppSettings":
        defaults = cls()
        def number(
            name: str,
            default: float,
            minimum: float,
            maximum: float,
            integer: bool = False,
            source: dict[str, Any] | None = None,
        ):
            # ``source`` is the nested Candidate threshold mapping when set;
            # otherwise it is the top-level saved settings mapping.
            payload = value if source is None else source
            try:
                parsed = int(payload[name]) if integer else float(payload[name])
                return max(minimum, min(maximum, parsed))
            except (KeyError, TypeError, ValueError):
                return default

        def text(name: str, default: str) -> str:
            candidate = value.get(name, default)
            return candidate if isinstance(candidate, str) else default

        def boolean(name: str, default: bool) -> bool:
            candidate = value.get(name, default)
            return candidate if isinstance(candidate, bool) else default

        def exclusions(raw: Any) -> list[dict[str, Any]]:
            """Keep only complete car-index/name pairs; included drivers are implicit."""

            if not isinstance(raw, list):
                return []
            entries: list[dict[str, Any]] = []
            seen: set[tuple[int, str]] = set()
            for item in raw:
                if not isinstance(item, dict):
                    continue
                raw_index = item.get("car_idx")
                raw_name = item.get("driver_name")
                if isinstance(raw_index, bool) or not isinstance(raw_name, str):
                    continue
                if not raw_name.strip():
                    continue
                try:
                    car_index = int(raw_index)
                except (TypeError, ValueError, OverflowError):
                    continue
                if car_index < 0 or (
                    isinstance(raw_index, float) and raw_index != car_index
                ):
                    continue
                key = (car_index, raw_name)
                if key in seen:
                    continue
                seen.add(key)
                entries.append({"car_idx": car_index, "driver_name": raw_name})
            return entries

        corner_mode = text("race_start_corner_mode", defaults.race_start_corner_mode)
        if corner_mode not in {"heuristic", "manual_frame", "manual_lap_pct", "seconds_after_start"}:
            corner_mode = defaults.race_start_corner_mode
        handoff = text("race_start_handoff", defaults.race_start_handoff)
        if handoff not in {"incident_auto_shot", "none"}:
            handoff = defaults.race_start_handoff

        scan_sessions_mode = text("scan_sessions_mode", defaults.scan_sessions_mode)
        if scan_sessions_mode not in {"current", "all", "custom"}:
            if scan_sessions_mode == "race_only":
                scan_sessions_mode = "current"
            else:
                scan_sessions_mode = defaults.scan_sessions_mode
        raw_scan_nums = value.get("scan_session_nums", defaults.scan_session_nums)
        scan_session_nums: list[int] = []
        if isinstance(raw_scan_nums, list):
            for item in raw_scan_nums:
                try:
                    scan_session_nums.append(int(item))
                except (TypeError, ValueError):
                    continue

        excluded_drivers = exclusions(value.get("excluded_drivers"))

        known = {
            "pre_roll": number("pre_roll", defaults.pre_roll, 0.0, 60.0),
            "post_roll": number("post_roll", defaults.post_roll, 0.0, 90.0),
            "output_dir": text("output_dir", defaults.output_dir),
            "video_dir": text("video_dir", defaults.video_dir),
            "auto_camera": boolean("auto_camera", defaults.auto_camera),
            "camera_group": number("camera_group", defaults.camera_group, 1, 99, integer=True),
            "camera_group_name": text("camera_group_name", defaults.camera_group_name).strip(),
            "camera_index": number("camera_index", defaults.camera_index, 0, 99, integer=True),
            "race_start_enabled": boolean("race_start_enabled", defaults.race_start_enabled),
            "race_start_auto_detect": boolean("race_start_auto_detect", defaults.race_start_auto_detect),
            "race_start_camera_group": number(
                "race_start_camera_group", defaults.race_start_camera_group, 1, 99, integer=True
            ),
            "race_start_camera_index": number(
                "race_start_camera_index", defaults.race_start_camera_index, 0, 99, integer=True
            ),
            "race_start_corner_mode": corner_mode,
            "race_start_handoff": handoff,
            "race_start_search_seconds": number(
                "race_start_search_seconds", defaults.race_start_search_seconds, 10.0, 300.0
            ),
            "event_name": text("event_name", defaults.event_name),
            "overlay_enabled": boolean("overlay_enabled", defaults.overlay_enabled),
            "intro_seconds": number("intro_seconds", defaults.intro_seconds, 0.0, 30.0),
            "broll_enabled": boolean("broll_enabled", defaults.broll_enabled),
            "broll_camera_group": number(
                "broll_camera_group", defaults.broll_camera_group, 1, 99, integer=True
            ),
            "broll_camera_index": number(
                "broll_camera_index", defaults.broll_camera_index, 0, 99, integer=True
            ),
            "broll_start_frame": number(
                "broll_start_frame", defaults.broll_start_frame, 0, 10_000_000, integer=True
            ),
            "broll_seconds": number("broll_seconds", defaults.broll_seconds, 1.0, 30.0),
            "broll_time_offset": number(
                "broll_time_offset", defaults.broll_time_offset, -30.0, 30.0
            ),
            "leaderboard_enabled": boolean("leaderboard_enabled", defaults.leaderboard_enabled),
            "leaderboard_rows": number(
                "leaderboard_rows", defaults.leaderboard_rows, 3, 12, integer=True
            ),
            "overlay_font_family": text("overlay_font_family", defaults.overlay_font_family),
            "overlay_fonts_dir": text("overlay_fonts_dir", defaults.overlay_fonts_dir),
            "overlay_time_offset": number(
                "overlay_time_offset", defaults.overlay_time_offset, -30.0, 30.0
            ),
            "overlay_width": number("overlay_width", defaults.overlay_width, 0, 7680, integer=True),
            "overlay_height": number("overlay_height", defaults.overlay_height, 0, 4320, integer=True),
            "overlay_fps": number("overlay_fps", defaults.overlay_fps, 0, 240, integer=True),
            "scan_sessions_mode": scan_sessions_mode,
            "scan_session_nums": scan_session_nums,
            "candidate_advanced_expanded": boolean(
                "candidate_advanced_expanded", defaults.candidate_advanced_expanded
            ),
            "overlay_advanced_expanded": boolean(
                "overlay_advanced_expanded", defaults.overlay_advanced_expanded
            ),
            "autoscroll_enabled": boolean(
                "autoscroll_enabled", defaults.autoscroll_enabled
            ),
            "hide_excluded": boolean("hide_excluded", defaults.hide_excluded),
            "event_types_expanded": boolean(
                "event_types_expanded", defaults.event_types_expanded
            ),
            "drivers_expanded": boolean("drivers_expanded", defaults.drivers_expanded),
        }
        filters = defaults.filters.copy()
        if isinstance(value.get("filters"), dict):
            for key, raw in value["filters"].items():
                if str(key) in defaults.filters:
                    filters[str(key)] = bool(raw)

        # Merge key-by-key: an older file missing some or all Candidate
        # thresholds keeps the default for each missing/invalid key.
        candidate_thresholds = defaults.candidate_thresholds.copy()
        saved_thresholds = value.get("candidate_thresholds")
        if isinstance(saved_thresholds, dict):
            for key, default in candidate_thresholds.items():
                minimum, maximum = CANDIDATE_THRESHOLD_LIMITS[key]
                candidate_thresholds[key] = number(
                    key,
                    default,
                    minimum,
                    maximum,
                    integer=key in CANDIDATE_THRESHOLD_INTEGER_KEYS,
                    source=saved_thresholds,
                )
        return cls(
            **known,
            filters=filters,
            candidate_thresholds=candidate_thresholds,
            excluded_drivers=excluded_drivers,
        )


class SettingsStore:
    """Atomic JSON persistence in the current user's application data folder."""

    def __init__(self, path: Path | None = None):
        if path is None:
            app_data = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
            path = app_data / "irHighlights" / "settings.json"
        self.path = Path(path)

    def load(self) -> AppSettings:
        if not self.path.exists():
            return AppSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            settings = AppSettings.from_dict(raw if isinstance(raw, dict) else {})
            settings.video_dir = migrate_legacy_video_dir(settings.video_dir)
            return settings
        except (OSError, ValueError, TypeError):
            # A corrupt preferences file must never stop the application from
            # opening. The next successful save replaces it.
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(settings.to_dict(), indent=2), encoding="utf-8")
        temporary.replace(self.path)
