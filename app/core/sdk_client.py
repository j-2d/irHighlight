from __future__ import annotations

import hashlib
import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, Signal

from .event_identity import (
    PROVENANCE_REPLAY_MARKER,
    SESSION_TAPE_ID,
    make_event_id,
)
from .ffmpeg import find_ffmpeg
from .models import Incident, ReplayState, TelemetrySample
from .settings import default_video_dir, legacy_video_dir, same_path


class IRacingConnectionError(RuntimeError):
    """Raised when the simulator cannot accept an SDK operation."""


def driver_name(car_idx: int | None, names: dict[int, str] | None = None) -> str:
    """Return a driver's name for a car index, or a blank/Unknown placeholder."""

    if car_idx is None or car_idx < 0:
        return ""
    return (names or {}).get(car_idx, "Unknown")


def _optional_bool(gateway: Any, name: str, default: bool) -> bool:
    """Read an optional boolean from a gateway/test double without failing a scan."""

    method = getattr(gateway, name, None)
    if not callable(method):
        return default
    try:
        return bool(method())
    except Exception:
        return default


class IRacingGateway:
    """Thin, testable adapter around pyirsdk's supported public API.

    Replay and camera commands are broadcasts handled by iRacing while the
    driver is out of the car. This adapter deliberately uses pyirsdk's named
    methods rather than its private broadcast implementation or simulated
    keypresses.
    """

    def __init__(self, sdk_factory: Callable[[], Any] | None = None, irsdk_module: Any | None = None):
        self._sdk_factory = sdk_factory
        self._irsdk = irsdk_module
        self._ir: Any | None = None

    def _module(self) -> Any:
        if self._irsdk is None:
            try:
                import irsdk  # type: ignore[import-not-found]
            except ImportError as exc:
                raise IRacingConnectionError(
                    "pyirsdk is not installed. Run: pip install -r requirements.txt"
                ) from exc
            self._irsdk = irsdk
        return self._irsdk

    def connect(self) -> None:
        if self._ir is not None:
            return
        factory = self._sdk_factory
        if factory is None:
            factory = self._module().IRSDK
        try:
            self._ir = factory()
            self._ir.startup()
        except Exception as exc:
            self._ir = None
            raise IRacingConnectionError(f"Could not start the iRacing SDK: {exc}") from exc
        if not self.is_connected:
            self.close()
            raise IRacingConnectionError(
                "Could not connect to iRacing shared memory. Start iRacing and load a replay first."
            )

    @property
    def is_connected(self) -> bool:
        if self._ir is None:
            return False
        value = getattr(self._ir, "is_connected", True)
        try:
            return bool(value() if callable(value) else value)
        except Exception:
            return False

    def close(self) -> None:
        if self._ir is None:
            return
        try:
            self._ir.shutdown()
        except Exception:
            pass
        finally:
            self._ir = None

    def value(self, key: str, default: Any = 0) -> Any:
        if self._ir is None:
            raise IRacingConnectionError("iRacing SDK is not connected.")
        try:
            result = self._ir[key]
            return default if result is None else result
        except Exception:
            return default

    @staticmethod
    def _as_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _as_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def replay_tape_id(self) -> str:
        """Best-effort fingerprint of the replay tape iRacing has loaded.

        pyirsdk exposes no tape id (no filename, path or id); ReplayFrameNum
        plus ReplayFrameNumEnd is a derived tape length, not a unique identity.
        This hashes observable tape metadata and is NOT a replay-file id. It
        deliberately reads the SDK vars directly rather than calling
        replay_state(), which calls this method.
        """

        try:
            frame = self._as_int(self.value("ReplayFrameNum", 0))
            frame_end = self._as_int(self.value("ReplayFrameNumEnd", 0))
        except Exception:
            frame, frame_end = 0, 0
        total_frames = max(0, frame + frame_end)

        track_name = ""
        try:
            track_name = str(self.track_info().get("track_name") or "").strip()
        except Exception:
            pass
        labels: list[str] = []
        try:
            for option in self.session_options() or []:
                if isinstance(option, dict):
                    label = str(option.get("label") or "").strip()
                    if label:
                        labels.append(label)
        except Exception:
            pass

        if not track_name and not labels and total_frames <= 0:
            return SESSION_TAPE_ID
        payload = json.dumps(
            {
                "track_name": track_name,
                "session_labels": sorted(labels),
                "total_frames": total_frames,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def replay_state(self) -> ReplayState:
        is_playing = bool(self.value("IsReplayPlaying", False))
        # IsReplayPlaying can report true while the replay is effectively paused
        # (play speed 0). Trust the speed when available so we don't block scans
        # or mis-report state on paused replays.
        try:
            speed = self.value("ReplayPlaySpeed", None)
            if speed is not None and self._as_int(speed, 1) == 0:
                is_playing = False
        except Exception:
            pass
        return ReplayState(
            frame=self._as_int(self.value("ReplayFrameNum", 0)),
            frame_end=self._as_int(self.value("ReplayFrameNumEnd", 0)),
            session_time=self._as_float(self.value("ReplaySessionTime", 0.0)),
            session_num=self._as_int(self.value("ReplaySessionNum", 0)),
            is_playing=is_playing,
            camera_car_idx=self._as_int(self.value("CamCarIdx", -1), -1),
            tape_id=self.replay_tape_id(),
        )

    def vidcap_enabled(self) -> bool:
        """Whether native video capture is enabled in iRacing's settings."""

        return bool(self.value("VidCapEnabled", False))

    def vidcap_active(self) -> bool:
        """Whether iRacing is currently recording a native video clip."""

        return bool(self.value("VidCapActive", False))

    @staticmethod
    def driver_name(car_idx: int | None, names: dict[int, str] | None = None) -> str:
        return driver_name(car_idx, names)

    @staticmethod
    def _session_entry_field(entry: Any, *names: str) -> Any:
        for name in names:
            if isinstance(entry, dict):
                value = entry.get(name)
            else:
                value = getattr(entry, name, None)
            if value is not None:
                return value
        return None

    def session_options(self) -> list[dict[str, Any]]:
        """Return replay sessions from SessionInfo for scan selection UI.

        SessionType is stable for race/practice/qualify classification, while
        SessionName often distinguishes heats/features. Missing/unparseable info
        returns an empty list so callers can fail open.
        """

        try:
            info = self.value("SessionInfo", None)
        except Exception:
            return []
        if not info:
            return []

        sessions = info.get("Sessions") if isinstance(info, dict) else getattr(info, "Sessions", None)
        if not isinstance(sessions, (list, tuple)):
            return []

        options: list[dict[str, Any]] = []
        for index, entry in enumerate(sessions):
            raw_num = self._session_entry_field(entry, "SessionNum", "SessionNumber", "SessionID")
            raw_type = self._session_entry_field(entry, "SessionType")
            raw_name = self._session_entry_field(entry, "SessionName", "SessionSubType")
            try:
                session_num = int(raw_num) if raw_num is not None else index
            except (TypeError, ValueError):
                session_num = index
            session_type = str(raw_type).strip() if raw_type is not None else ""
            session_name = str(raw_name).strip() if raw_name is not None else ""
            label_base = session_name or session_type or f"Session {session_num}"
            options.append(
                {
                    "num": session_num,
                    "session_type": session_type,
                    "session_name": session_name,
                    "label": f"{label_base} (S{session_num})",
                }
            )
        return options

    @staticmethod
    def default_scan_session_nums(options: list[dict[str, Any]]) -> set[int]:
        race_nums: set[int] = set()
        for option in options:
            try:
                num = int(option.get("num"))
            except (TypeError, ValueError):
                continue
            session_type = str(option.get("session_type", "") or "")
            session_name = str(option.get("session_name", "") or "")
            combined = f"{session_type} {session_name}".lower()
            if "race" in combined or "heat" in combined or "feature" in combined:
                race_nums.add(num)
        if race_nums:
            return race_nums
        nums: set[int] = set()
        for option in options:
            try:
                nums.add(int(option.get("num")))
            except (TypeError, ValueError):
                continue
        return nums

    def session_types(self) -> dict[int, str]:
        """Map replay session numbers to session type names.

        Uses SessionInfo (session YAML) which pyirsdk exposes through the
        same __getitem__ path as telemetry vars. Missing/unparseable info
        returns an empty map so callers can fail open.
        """

        options = self.session_options()
        if options:
            types: dict[int, str] = {}
            for option in options:
                try:
                    num = int(option.get("num"))
                except (TypeError, ValueError):
                    continue
                name = str(option.get("session_type") or option.get("session_name") or "").strip()
                if name:
                    types[num] = name
            if types:
                return types

        try:
            info = self.value("SessionInfo", None)
        except Exception:
            return {}
        if not info:
            return {}

        sessions = None
        if isinstance(info, dict):
            sessions = info.get("Sessions")
        else:
            sessions = getattr(info, "Sessions", None)
        if not isinstance(sessions, (list, tuple)):
            return {}

        types = {}
        for index, entry in enumerate(sessions):
            if isinstance(entry, dict):
                raw_num = entry.get("SessionNum", entry.get("SessionNumber", index))
                raw_type = entry.get("SessionType", entry.get("SessionName", ""))
            else:
                raw_num = getattr(entry, "SessionNum", getattr(entry, "SessionNumber", index))
                raw_type = getattr(entry, "SessionType", getattr(entry, "SessionName", ""))
            try:
                session_num = int(raw_num)
            except (TypeError, ValueError):
                continue
            name = str(raw_type).strip() if raw_type is not None else ""
            if name:
                types[session_num] = name
        return types

    def track_info(self) -> dict[str, str]:
        """Return the replay's track names from WeekendInfo session YAML.

        pyirsdk exposes session info through the same ``__getitem__`` path as
        telemetry vars, and entries may be dictionaries or attribute objects.
        Missing YAML must never block a run, so failures return blank strings.
        """

        def read(entry: Any, *names: str) -> str:
            for name in names:
                if isinstance(entry, dict):
                    raw = entry.get(name)
                else:
                    raw = getattr(entry, name, None)
                if raw is not None:
                    text = str(raw).strip()
                    if text:
                        return text
            return ""

        try:
            info = self.value("WeekendInfo", None)
        except Exception:
            info = None
        if not info:
            return {"track_name": "", "track_display_name": "", "track_config_name": ""}
        display = read(info, "TrackDisplayName", "TrackName")
        config = read(info, "TrackConfigName")
        fallback = read(info, "TrackName")
        display_name = display or fallback
        track_name = display_name
        if display_name and config:
            track_name = f"{display_name} - {config}"
        return {
            "track_name": track_name,
            "track_display_name": display_name,
            "track_config_name": config,
        }

    @staticmethod
    def is_practice_or_qualifying_session(session_type: str | None) -> bool:
        value = (session_type or "").strip().lower()
        return "practice" in value or "qualif" in value or "warmup" in value

    def driver_names(self) -> dict[int, str]:
        """Map car indexes to driver names from iRacing's DriverInfo session string.

        Session info may still be None just after connecting, and entries can
        be dictionaries or attribute objects, so tolerate either representation.
        """

        try:
            info = self.value("DriverInfo", None)
        except Exception:
            return {}
        if not info:
            return {}
        if isinstance(info, dict):
            drivers = info.get("Drivers")
        elif isinstance(info, (list, tuple)):
            drivers = info
        else:
            drivers = getattr(info, "Drivers", None)
        if drivers is None:
            return {}
        if isinstance(drivers, dict):
            entries: list[Any] = []
            for key, value in drivers.items():
                if isinstance(value, (dict, list, tuple)) or hasattr(value, "CarIdx"):
                    entries.append(value)
                else:
                    # A simple {car_idx: name} mapping is also accepted.
                    entries.append({"CarIdx": key, "UserName": value})
        elif isinstance(drivers, (list, tuple)):
            entries = list(drivers)
        else:
            return {}

        names: dict[int, str] = {}
        for entry in entries:
            if isinstance(entry, dict):
                raw_idx = entry.get("CarIdx", entry.get("carIdx", -1))
                raw_name = (
                    entry.get("UserName")
                    or entry.get("DisplayName")
                    or entry.get("AbbrevName")
                    or ""
                )
            else:
                raw_idx = getattr(entry, "CarIdx", getattr(entry, "carIdx", -1))
                raw_name = (
                    getattr(entry, "UserName", "")
                    or getattr(entry, "DisplayName", "")
                    or getattr(entry, "AbbrevName", "")
                    or ""
                )
            car_idx = self._as_int(raw_idx, -1)
            name = str(raw_name).strip() if raw_name is not None else ""
            if car_idx >= 0 and name:
                names[car_idx] = name
        return names

    def camera_groups(self) -> list[dict[str, Any]]:
        """Return camera groups from iRacing CameraInfo session data.

        The shape is intentionally small and JSON-friendly for GUI/settings use.
        """

        try:
            info = self.value("CameraInfo", None)
        except Exception:
            return []
        if not info:
            return []

        groups = info.get("Groups") if isinstance(info, dict) else getattr(info, "Groups", None)
        if not isinstance(groups, (list, tuple)):
            return []

        result: list[dict[str, Any]] = []
        for entry in groups:
            if isinstance(entry, dict):
                raw_num = entry.get("GroupNum", entry.get("GroupID", -1))
                raw_name = entry.get("GroupName", entry.get("Name", ""))
                cameras = entry.get("Cameras", [])
            else:
                raw_num = getattr(entry, "GroupNum", getattr(entry, "GroupID", -1))
                raw_name = getattr(entry, "GroupName", getattr(entry, "Name", ""))
                cameras = getattr(entry, "Cameras", [])
            group_num = self._as_int(raw_num, -1)
            if group_num < 1:
                continue
            name = str(raw_name).strip() if raw_name is not None else ""
            camera_count = len(cameras) if isinstance(cameras, (list, tuple)) else 0
            result.append({"group_num": group_num, "name": name, "camera_count": camera_count})
        result.sort(key=lambda item: item["group_num"])
        return result

    def telemetry_sample(self) -> TelemetrySample:
        surfaces_raw = self.value("CarIdxTrackSurface", [])
        lap_pct_raw = self.value("CarIdxLapDistPct", [])
        try:
            surfaces = [int(item) for item in surfaces_raw]
        except Exception:
            surfaces = []
        try:
            lap_pct = [float(item) for item in lap_pct_raw]
        except Exception:
            lap_pct = []
        state = self.replay_state()
        return TelemetrySample(
            replay_time=state.session_time,
            frame=state.frame,
            frame_end=state.frame_end,
            player_car_idx=self._as_int(self.value("PlayerCarIdx", -1), -1),
            player_incidents=self._as_int(self.value("PlayerCarMyIncidentCount", 0)),
            player_track_surface=self._as_int(self.value("PlayerTrackSurface", 0)),
            speed_mps=self._as_float(self.value("Speed", 0.0)),
            yaw_rate=self._as_float(self.value("YawRate", 0.0)),
            lat_accel=self._as_float(self.value("LatAccel", 0.0)),
            long_accel=self._as_float(self.value("LongAccel", 0.0)),
            car_track_surfaces=surfaces,
            car_lap_dist_pct=lap_pct,
            replay_session_num=state.session_num,
            is_replay_playing=state.is_playing,
            replay_tape_id=state.tape_id,
        )

    def _constant(self, enum_name: str, value_name: str, fallback: int) -> int:
        module = self._module()
        enum = getattr(module, enum_name, None)
        return int(getattr(enum, value_name, fallback))

    def _command(self, method_name: str, *args: Any) -> Any:
        if self._ir is None:
            raise IRacingConnectionError("iRacing SDK is not connected.")
        method = getattr(self._ir, method_name, None)
        if not callable(method):
            raise IRacingConnectionError(
                f"Installed pyirsdk does not provide {method_name}(). Update pyirsdk and retry."
            )
        try:
            result = method(*args)
        except Exception as exc:
            raise IRacingConnectionError(f"iRacing rejected {method_name}: {exc}") from exc
        # pyirsdk documents 0 as an unsuccessful broadcast; None is allowed by
        # test doubles and older wrappers which do not return a status.
        if result == 0:
            raise IRacingConnectionError(f"iRacing rejected {method_name}.")
        return result

    def set_play_speed(self, speed: int, slow_motion: bool = False) -> None:
        self._command("replay_set_play_speed", int(speed), bool(slow_motion))

    def pause(self) -> None:
        self.set_play_speed(0)

    def play(self, speed: int = 1) -> None:
        self.set_play_speed(max(1, int(speed)))

    def seek_absolute_frame(self, frame: int) -> None:
        self._command(
            "replay_set_play_position",
            self._constant("RpyPosMode", "begin", 0),
            max(0, int(frame)),
        )

    def seek_relative_frame(self, frames: int) -> None:
        """Seek a number of frames relative to the current replay position."""

        self._command(
            "replay_set_play_position",
            self._constant("RpyPosMode", "current", 1),
            int(frames),
        )

    def next_incident(self) -> None:
        self._command(
            "replay_search",
            self._constant("RpySrchMode", "next_incident", 9),
        )

    def next_session(self) -> None:
        self._command(
            "replay_search",
            self._constant("RpySrchMode", "next_session", 7),
        )

    def set_incident_camera(self, group: int = 1, camera: int = 0) -> None:
        # pyirsdk packs var1 as (var1 << 16) with no 16-bit mask. csMode values
        # like at_incident are negative (-3), so pass the masked 16-bit value to
        # get the correct WPARAM layout.
        incident_pos = self._constant("csMode", "at_incident", -3) & 0xFFFF
        self._command(
            "cam_switch_pos",
            incident_pos,
            max(1, int(group)),
            max(0, int(camera)),
        )

    def set_leader_camera(self, group: int = 1, camera: int = 0) -> None:
        """Select iRacing's leader-focused camera for a B-roll pass."""

        # Like csMode=at_incident (-3), csMode=at_leader (-2) must be masked to
        # 16 bits so pyirsdk packs it into the correct WPARAM layout.
        leader_pos = self._constant("csMode", "at_leader", -2) & 0xFFFF
        self._command(
            "cam_switch_pos",
            leader_pos,
            max(1, int(group)),
            max(0, int(camera)),
        )

    def _set_camera_state_flag(self, flag_name: str, enabled: bool, fallback: int) -> None:
        flag = self._constant("CameraState", flag_name, fallback) & 0xFFFF
        state = self._as_int(self.value("CamCameraState", 0)) & 0xFFFF
        new_state = (state | flag) if enabled else (state & ~flag)
        self._command("cam_set_state", new_state & 0xFFFF)

    def set_auto_shot(self, enabled: bool) -> None:
        """Turn only the auto-shot bit on or off, preserving all other flags."""

        self._set_camera_state_flag("use_auto_shot_selection", enabled, 0x0010)

    def set_ui_hidden(self, hidden: bool) -> None:
        """Hide/show iRacing's in-game UI overlay, preserving other camera state bits."""

        self._set_camera_state_flag("ui_hidden", hidden, 0x0008)

    def set_camera_state(self, state: int) -> None:
        """Restore a previously captured full camera state."""

        self._command("cam_set_state", self._as_int(state) & 0xFFFF)

    def _car_number_for_idx(self, car_idx: int | None) -> str | int | None:
        """Resolve a car index to an iRacing car number for cam_switch_num.

        pyirsdk's cam_switch_num expects a car number (string/number), not a
        CarIdx. Passing CarIdx selects the wrong car or the pace car.
        """

        if car_idx is None or car_idx < 0:
            return None
        try:
            info = self.value("DriverInfo", None)
        except Exception:
            return None
        drivers = None
        if isinstance(info, dict):
            drivers = info.get("Drivers")
        else:
            drivers = getattr(info, "Drivers", None)
        if not isinstance(drivers, (list, tuple)):
            return None
        for entry in drivers:
            if isinstance(entry, dict):
                raw_idx = entry.get("CarIdx", entry.get("carIdx", -1))
                raw_num = entry.get("CarNumberRaw", entry.get("CarNumber", None))
            else:
                raw_idx = getattr(entry, "CarIdx", getattr(entry, "carIdx", -1))
                raw_num = getattr(entry, "CarNumberRaw", getattr(entry, "CarNumber", None))
            if self._as_int(raw_idx, -1) != car_idx:
                continue
            if raw_num is None:
                return None
            # Keep numeric strings as strings so pyirsdk preserves leading zeros.
            if isinstance(raw_num, str):
                raw_num = raw_num.strip()
                if not raw_num:
                    return None
                try:
                    int(raw_num)
                except ValueError:
                    return raw_num
                return raw_num
            try:
                return int(raw_num)
            except (TypeError, ValueError):
                return str(raw_num)
        return None

    def set_car_camera(self, car_idx: int | None, group: int = 1, camera: int = 0) -> None:
        """Reselect a car-focused camera, or the plain group/camera when unknown."""

        self.set_camera(group=group, camera=camera, car_idx=car_idx)

    def set_incident_auto_camera(self, group: int = 1, camera: int = 0) -> None:
        self._command(
            "cam_set_state",
            self._constant("CameraState", "use_auto_shot_selection", 0x0010),
        )
        self.set_incident_camera(group, camera)

    def set_camera(self, group: int = 1, camera: int = 0, car_idx: int | None = None) -> None:
        """Switch to a normal camera group, optionally focusing a car index."""

        if car_idx is not None and car_idx >= 0:
            car_number = self._car_number_for_idx(car_idx)
            if car_number is not None:
                self._command(
                    "cam_switch_num",
                    car_number,
                    max(1, int(group)),
                    max(0, int(camera)),
                )
                return
        self._command("cam_switch_num", 0, max(1, int(group)), max(0, int(camera)))

    def set_auto_shot_camera(
        self, group: int = 1, camera: int = 0, car_idx: int | None = None
    ) -> None:
        """Enable iRacing auto-shot selection with a best-effort focus target."""

        self._command(
            "cam_set_state",
            self._constant("CameraState", "use_auto_shot_selection", 0x0010),
        )
        if car_idx is not None and car_idx >= 0:
            try:
                self.set_camera(group=group, camera=camera, car_idx=car_idx)
                return
            except IRacingConnectionError:
                pass
        # Fallback to incident camera context for backward compatibility.
        self.set_incident_camera(group, camera)

    def start_video_capture(self) -> None:
        self._command(
            "video_capture",
            self._constant("VideoCaptureMode", "start_video_capture", 1),
        )

    def end_video_capture(self) -> None:
        self._command(
            "video_capture",
            self._constant("VideoCaptureMode", "end_video_capture", 2),
        )


def wait_for_frame(
    gateway: IRacingGateway,
    target_frame: int,
    *,
    timeout: float = 10.0,
    tolerance: int = 2,
    stop_requested: Callable[[], bool] | None = None,
) -> ReplayState | None:
    """Wait for an asynchronous replay seek to reach a target frame."""

    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if stop_requested and stop_requested():
            return None
        state = gateway.replay_state()
        if abs(state.frame - target_frame) <= tolerance:
            return state
        time.sleep(0.05)
    return None


def wait_until_paused(
    gateway: IRacingGateway,
    *,
    timeout: float = 2.0,
    stop_requested: Callable[[], bool] | None = None,
) -> ReplayState | None:
    """Issue pause and verify the replay actually stopped advancing."""

    if stop_requested and stop_requested():
        return None
    state = gateway.replay_state()
    if not state.is_playing:
        return state
    gateway.pause()
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if stop_requested and stop_requested():
            return None
        state = gateway.replay_state()
        if not state.is_playing:
            return state
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def wait_for_seek(
    gateway: IRacingGateway,
    target_frame: int,
    *,
    timeout: float = 12.0,
    tolerance: int = 2,
    nearby_tolerance: int = 60,
    settle_seconds: float = 0.5,
    stop_requested: Callable[[], bool] | None = None,
) -> ReplayState | None:
    """Wait for a seek, accepting a nearby frame only after it settles.

    iRacing sometimes clamps a seek forward to the first frame of the next
    session. A nearby frame after the target that stays put is a legitimate
    landing; one that keeps moving is a slow seek that may still reach the
    requested frame. A frame behind the target is not accepted: that usually
    means the seek was dropped and the play head simply stayed put.
    """

    deadline = time.monotonic() + max(0.0, float(timeout))
    nearby_frame: int | None = None
    nearby_since: float | None = None
    while True:
        if stop_requested and stop_requested():
            return None
        state = gateway.replay_state()
        offset = abs(state.frame - target_frame)
        if offset <= tolerance:
            return state
        if not state.is_playing and 0 < state.frame - target_frame <= nearby_tolerance:
            if state.frame != nearby_frame:
                nearby_frame = state.frame
                nearby_since = time.monotonic()
            elif nearby_since is not None and time.monotonic() - nearby_since >= max(0.0, settle_seconds):
                return state
        else:
            nearby_frame = None
            nearby_since = None
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


class PreflightWorker(QThread):
    status = Signal(str)
    checked = Signal(object)
    error = Signal(str)

    def __init__(self, video_dir: str = "", parent=None,
                 gateway_factory: Callable[[], IRacingGateway] = IRacingGateway):
        super().__init__(parent)
        self.video_dir = video_dir
        self.gateway_factory = gateway_factory

    def run(self) -> None:
        gateway: IRacingGateway | None = None
        try:
            gateway = self.gateway_factory()
            gateway.connect()
            state = gateway.replay_state()
            track_name = ""
            track_info = getattr(gateway, "track_info", None)
            if callable(track_info):
                try:
                    info = track_info()
                    if isinstance(info, dict):
                        track_name = str(info.get("track_name", ""))
                except Exception:
                    track_name = ""
            video_path = Path(self.video_dir).expanduser() if self.video_dir else None
            disk_probe = video_path
            while disk_probe and not disk_probe.exists() and disk_probe.parent != disk_probe:
                disk_probe = disk_probe.parent
            try:
                free_bytes = shutil.disk_usage(disk_probe or Path.home()).free
            except OSError:
                free_bytes = None
            camera_groups: list[dict[str, Any]] = []
            try:
                camera_groups = gateway.camera_groups()
            except Exception:
                camera_groups = []
            sessions: list[dict[str, Any]] = []
            try:
                session_options = getattr(gateway, "session_options", None)
                if callable(session_options):
                    raw_sessions = session_options()
                    if isinstance(raw_sessions, list):
                        sessions = [s for s in raw_sessions if isinstance(s, dict)]
            except Exception:
                sessions = []
            report = {
                "connected": True,
                "replay_loaded": state.has_replay,
                "frame": state.frame,
                "total_frames": state.total_frames,
                "session_num": state.session_num,
                "track_name": track_name,
                "video_dir": self.video_dir,
                "video_dir_exists": bool(video_path and video_path.is_dir()),
                "free_bytes": free_bytes,
                "ffmpeg_available": bool(find_ffmpeg()),
                "vidcap_enabled": _optional_bool(gateway, "vidcap_enabled", True),
                "vidcap_active": _optional_bool(gateway, "vidcap_active", False),
                "camera_groups": camera_groups,
                "sessions": sessions,
            }
            if not report["vidcap_enabled"]:
                self.status.emit(
                    "Native video capture is disabled in iRacing. Enable it in "
                    "Options > Video > Video Capture and verify the configured video folder."
                )
            if state.has_replay:
                self.status.emit(
                    f"Connected to iRacing. Replay at frame {state.frame:,} of {state.total_frames:,}."
                )
            else:
                self.status.emit("Connected to iRacing, but no replay is loaded.")
            if track_name:
                self.status.emit(f"Detected track: {track_name}")
            if video_path and not video_path.is_dir():
                self.status.emit(
                    f"Configured native video folder does not exist yet: {video_path}. "
                    "Verify it matches iRacing's video-capture folder."
                )
            if video_path:
                usual = default_video_dir()
                if not same_path(video_path, usual):
                    self.status.emit(
                        f"Configured native video folder ({video_path}) differs from the usual "
                        f"iRacing folder ({usual}). Verify it matches iRacing's video-capture folder."
                    )
                if same_path(video_path, legacy_video_dir()) and not same_path(usual, legacy_video_dir()):
                    self.status.emit(
                        "The configured folder is the old non-OneDrive path; iRacing normally "
                        f"writes to {usual}. Update the Native video folder setting."
                    )
            if free_bytes is not None:
                self.status.emit(f"Available disk space for capture: {free_bytes / (1024 ** 3):.1f} GB.")
            if not report["ffmpeg_available"]:
                self.status.emit("FFmpeg was not found; native clips will be preserved separately.")
            self.checked.emit(report)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            if gateway:
                gateway.close()


# iRacing's replay "next incident" search advances the play head by five
# seconds when no incident marker exists ahead of it. A real run recorded 695
# "incidents" from one replay, 691 of them exactly 300 frames (5 s) apart,
# because those fallback steps were mistaken for markers.
FALLBACK_STEP_SECONDS = 5.0
FALLBACK_STEP_TOLERANCE = 0.25
# Require a long run before treating it as fallback: three genuine markers can
# legitimately be 5 s apart, but a real no-marker search keeps stepping.
FALLBACK_STEP_RUN = 5


class OfficialIncidentScanner(QThread):
    """Enumerate iRacing's own replay incident markers without real-time playback."""

    incident_found = Signal(object)
    status = Signal(str)
    progress = Signal(int, int)
    scan_complete = Signal(object)
    finished_scan = Signal()
    error = Signal(str)

    @staticmethod
    def _emit_scan_complete(worker: "OfficialIncidentScanner", events: list[Incident], cancelled: bool) -> None:
        try:
            worker.scan_complete.emit((events, cancelled))
        except TypeError:
            # Backward compatibility for tests/doubles that still expect the
            # historical single-argument signal shape.
            worker.scan_complete.emit(events)

    def __init__(self, max_incidents: int = 2000, command_timeout: float = 8.0, parent=None,
                 gateway_factory: Callable[[], IRacingGateway] = IRacingGateway,
                 no_progress_timeout: float = 4.0,
                 selected_session_nums: set[int] | None = None):
        super().__init__(parent)
        self.max_incidents = max(1, int(max_incidents))
        self.command_timeout = max(1.0, float(command_timeout))
        # Long enough for replay_search on a large tape, but still shorter than
        # a full command timeout so a repeated marker does not stall the scan.
        self.no_progress_timeout = max(1.0, float(no_progress_timeout))
        self.gateway_factory = gateway_factory
        self.selected_session_nums = (
            None if selected_session_nums is None else {int(n) for n in selected_session_nums}
        )
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def _wait_for_next_frame(
        self, gateway: IRacingGateway, before_frame: int, *, timeout: float | None = None
    ) -> ReplayState | None:
        """Wait for a forward move, but fail fast on a repeated marker."""

        wait = self.command_timeout if timeout is None else max(0.1, timeout)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and not self._stop:
            state = gateway.replay_state()
            if state.frame > before_frame:
                return state
            time.sleep(0.05)
        return None

    def _nudge_forward(self, gateway: IRacingGateway, frame: int) -> int | None:
        """Step one frame past a stuck marker so the next search can advance."""

        target = frame + 1
        try:
            relative_seek = getattr(gateway, "seek_relative_frame", None)
            if callable(relative_seek):
                relative_seek(1)
            else:
                # Test doubles and older gateways only expose the begin-mode seek.
                gateway.seek_absolute_frame(target)
        except IRacingConnectionError:
            return None
        # A tolerance-based wait accepts the pre-seek frame (target - 1) on the
        # first poll, before the asynchronous seek has landed, and the
        # ``state.frame < target`` check below then abandons the nudge. Poll
        # until the play head has actually reached the target instead.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not self._stop:
            state = gateway.replay_state()
            if state.frame >= target:
                return state.frame
            time.sleep(0.05)
        return None

    def run(self) -> None:
        gateway: IRacingGateway | None = None
        events: list[Incident] = []
        original_state: ReplayState | None = None
        was_cancelled = False
        try:
            gateway = self.gateway_factory()
            gateway.connect()
            # Session info is fetched once: individual markers only need the
            # camera's car index, and the driver list does not change mid-scan.
            driver_names: dict[int, str] = {}
            names_method = getattr(gateway, "driver_names", None)
            if callable(names_method):
                try:
                    names = names_method()
                    if isinstance(names, dict):
                        driver_names = names
                except Exception:
                    driver_names = {}
            session_types: dict[int, str] = {}
            types_method = getattr(gateway, "session_types", None)
            if callable(types_method):
                try:
                    raw_types = types_method()
                    if isinstance(raw_types, dict):
                        session_types = {int(k): str(v) for k, v in raw_types.items()}
                except Exception:
                    session_types = {}
            original_state = gateway.replay_state()
            if not original_state.has_replay:
                raise IRacingConnectionError(
                    "No replay is loaded. Launch the selected .rpy in iRacing, remain out of the car, then retry."
                )

            self.status.emit("Finding iRacing replay incident markers…")
            gateway.pause()
            # A failed pause is not harmless: normal playback would advance the
            # play head during each search, producing hundreds of evenly spaced
            # "markers" that are not incidents at all.
            paused = False
            pause_deadline = time.monotonic() + 2.0
            while time.monotonic() < pause_deadline and not self._stop:
                if not gateway.replay_state().is_playing:
                    paused = True
                    break
                time.sleep(0.05)
            if self._stop:
                was_cancelled = True
                self.status.emit("Incident discovery cancelled.")
                return
            if not paused:
                state = gateway.replay_state()
                # Last-ditch: force pause again and accept speed-0 as paused even
                # if IsReplayPlaying is stale. Scanning with an actually advancing
                # replay is dangerous, but false-positive blocking is also bad.
                try:
                    gateway.pause()
                    time.sleep(0.15)
                    state = gateway.replay_state()
                except Exception:
                    pass
                if state.is_playing:
                    raise IRacingConnectionError(
                        "The replay is still playing. Pause it in iRacing before scanning so "
                        "incident markers are not confused with normal playback."
                    )
            gateway.seek_absolute_frame(0)
            # A tolerance here would let the scan begin at frame 1 or 2 and
            # silently skip incident markers in the first frames of the tape.
            # replay_search(next_incident) searches strictly forward, so a
            # marker located exactly at frame 0 cannot be emitted by this scan;
            # no synthetic marker is invented for it.
            at_start = wait_for_frame(
                gateway, 0, timeout=self.command_timeout, tolerance=0,
                stop_requested=lambda: self._stop,
            )
            if at_start is None:
                if self._stop:
                    was_cancelled = True
                    self.status.emit("Incident discovery cancelled.")
                    return
                raise IRacingConnectionError("Timed out while seeking to the beginning of the replay.")

            explicit_sessions = self.selected_session_nums is not None

            # When scanning a subset of sessions, jump to the first selected session
            # to avoid traversing the whole replay tape from frame 0.
            start_session_num: int | None = None
            if explicit_sessions and (self.selected_session_nums or set()):
                start_session_num = min(self.selected_session_nums)
                current_session = at_start.session_num
                next_session = getattr(gateway, "next_session", None)
                if callable(next_session) and current_session != start_session_num:
                    hops = 0
                    while current_session != start_session_num and hops < 64 and not self._stop:
                        prev_frame = gateway.replay_state().frame
                        prev_session = current_session
                        try:
                            next_session()
                        except IRacingConnectionError:
                            break
                        moved = self._wait_for_next_frame(gateway, prev_frame, timeout=3.0)
                        if moved is None:
                            break
                        current_session = moved.session_num
                        if current_session == prev_session:
                            break
                        if current_session > start_session_num:
                            # next_session skipped target (e.g. empty session); fall back
                            # to scanning from here and rely on session filter.
                            break
                        hops += 1
                at_start = gateway.replay_state()
                if at_start.session_num == start_session_num:
                    self.status.emit(f"Starting scan at session S{start_session_num}.")
                else:
                    self.status.emit(
                        f"Could not jump exactly to session S{start_session_num}; scanning from current replay position with session filter."
                    )

            # DriverInfo/SessionInfo are parsed from session YAML and can be
            # empty immediately after connecting. The seek above gives them
            # time to load, so retry before scanning/attributing.
            info_deadline = time.monotonic() + 1.5
            while time.monotonic() < info_deadline and not self._stop:
                if not driver_names and callable(names_method):
                    try:
                        names = names_method()
                        if isinstance(names, dict) and names:
                            driver_names = names
                    except Exception:
                        pass
                if not session_types and callable(types_method):
                    try:
                        raw_types = types_method()
                        if isinstance(raw_types, dict) and raw_types:
                            session_types = {int(k): str(v) for k, v in raw_types.items()}
                    except Exception:
                        pass
                if (driver_names or not callable(names_method)) and (
                    session_types or not callable(types_method)
                ):
                    break
                time.sleep(0.1)
            session_options = []
            options_method = getattr(gateway, "session_options", None)
            if callable(options_method):
                try:
                    raw_options = options_method()
                    if isinstance(raw_options, list):
                        session_options = [opt for opt in raw_options if isinstance(opt, dict)]
                except Exception:
                    session_options = []

            explicit_sessions = self.selected_session_nums is not None
            if explicit_sessions:
                selected = self.selected_session_nums or set()
                if not selected:
                    self.status.emit("No sessions selected for official incident scan.")
                    ended_normally = True
                    return
                selected_labels = []
                for option in session_options:
                    try:
                        num = int(option.get("num"))
                    except (TypeError, ValueError):
                        continue
                    if num in selected:
                        selected_labels.append(str(option.get("label") or f"S{num}"))
                if not selected_labels:
                    selected_labels = [f"S{num}" for num in sorted(selected)]
                self.status.emit(f"Scanning sessions: {', '.join(selected_labels)}.")
                ignored_sessions: set[int] = set()
            else:
                ignored_sessions = {
                    num for num, name in session_types.items()
                    if IRacingGateway.is_practice_or_qualifying_session(name)
                }
                if ignored_sessions:
                    ignored_names = ", ".join(
                        f"S{num} {session_types.get(num, '')}".strip()
                        for num in sorted(ignored_sessions)
                    )
                    self.status.emit(f"Ignoring practice/qualifying sessions: {ignored_names}.")

            last_frame = at_start.frame
            seen_frames: set[int] = set()
            # Markers are held back briefly so a fallback step can be retracted
            # before it ever reaches the table.
            pending: list[Incident] = []
            # Measuring from the scan start means a replay with no markers at
            # all is recognised from the very first 5 s step. Frame delta is used
            # instead of session time because session time resets at session
            # boundaries and would make a boundary crossing look like a real marker.
            last_marker_frame = at_start.frame
            fallback_steps = 0
            stopped_by_fallback = False
            ended_normally = False

            def emit_pending() -> None:
                while pending:
                    event = pending.pop(0)
                    events.append(event)
                    self.incident_found.emit(event)
                    self.progress.emit(len(events), self.max_incidents)

            for number in range(1, self.max_incidents + 1):
                if self._stop:
                    was_cancelled = True
                    self.status.emit("Incident discovery cancelled.")
                    break
                gateway.next_incident()
                state = self._wait_for_next_frame(gateway, last_frame, timeout=self.no_progress_timeout)
                if state is None and not self._stop:
                    # Duplicate/same-frame markers, or a flaky start-of-tape
                    # search, can leave the play head unchanged. Retry with small
                    # forward nudges before declaring the end of the tape.
                    probe_frame = last_frame
                    for _ in range(5):
                        if self._stop:
                            break
                        nudged_frame = self._nudge_forward(gateway, probe_frame)
                        if nudged_frame is None:
                            break
                        probe_frame = nudged_frame
                        gateway.next_incident()
                        state = self._wait_for_next_frame(
                            gateway, probe_frame, timeout=self.no_progress_timeout
                        )
                        if state is not None and state.frame > last_frame:
                            break
                if state is None or state.frame <= last_frame:
                    ended_normally = True
                    break
                last_frame = state.frame
                if state.frame in seen_frames:
                    continue
                seen_frames.add(state.frame)
                if explicit_sessions:
                    if state.session_num not in (self.selected_session_nums or set()):
                        continue
                elif state.session_num in ignored_sessions:
                    continue

                try:
                    camera_car_idx = int(getattr(state, "camera_car_idx", -1))
                except (TypeError, ValueError):
                    camera_car_idx = -1
                car_idx = camera_car_idx if camera_car_idx >= 0 else None
                kind = "Replay incident marker"
                event = Incident(
                    time=state.session_time,
                    frame=state.frame,
                    session_num=state.session_num,
                    car_idx=car_idx,
                    driver_name=(driver_name(car_idx, driver_names) if car_idx is not None else ""),
                    kind=kind,
                    description=(
                        f"iRacing replay incident marker at frame {state.frame:,}. "
                        "Review the clip to determine the incident type."
                    ),
                    source="iRacing replay marker",
                    provenance=PROVENANCE_REPLAY_MARKER,
                    replay_tape_id=original_state.tape_id,
                    event_id=make_event_id(original_state.tape_id, state.frame, kind),
                )
                pending.append(event)

                fallback_step_frames = round(FALLBACK_STEP_SECONDS * 60)
                fallback_tolerance_frames = max(1, round(FALLBACK_STEP_TOLERANCE * 60))
                if abs(state.frame - last_marker_frame - fallback_step_frames) <= fallback_tolerance_frames:
                    fallback_steps += 1
                else:
                    fallback_steps = 0
                last_marker_frame = state.frame

                if fallback_steps >= FALLBACK_STEP_RUN:
                    # Several identical five-second steps in a row are the
                    # search's no-incident fallback, not markers. Drop that run
                    # and keep the marker found before it.
                    del pending[-min(fallback_steps, len(pending)):]
                    emit_pending()
                    stopped_by_fallback = True
                    break

                while len(pending) > FALLBACK_STEP_RUN:
                    oldest = pending.pop(0)
                    events.append(oldest)
                    self.incident_found.emit(oldest)
                    self.progress.emit(len(events), self.max_incidents)

            if stopped_by_fallback:
                self.status.emit(
                    f"Found {len(events)} replay incident marker(s). iRacing's incident search then "
                    "advanced five seconds at a time without finding another marker, so the scan "
                    "stopped instead of recording playback steps as incidents."
                )
            elif ended_normally:
                emit_pending()
                self.status.emit(f"Found {len(events)} replay incident marker(s).")
            elif self._stop or was_cancelled:
                was_cancelled = True
                emit_pending()
            elif number >= self.max_incidents:
                emit_pending()
                self.status.emit(
                    f"Stopped after {self.max_incidents} markers to avoid an unexpected replay-search loop."
                )
            else:
                emit_pending()
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            if gateway:
                try:
                    if original_state is not None:
                        gateway.pause()
                        gateway.seek_absolute_frame(original_state.frame)
                        wait_for_frame(gateway, original_state.frame, timeout=3.0)
                        if original_state.is_playing and not self._stop:
                            gateway.play()
                    else:
                        gateway.pause()
                except Exception:
                    pass
                gateway.close()
            self._emit_scan_complete(self, events, was_cancelled or self._stop)
            self.finished_scan.emit()


class ReplayJumpWorker(QThread):
    """Seek to a reviewed event and optionally apply the incident auto camera."""

    status = Signal(str)
    done = Signal(object)
    error = Signal(str)

    def __init__(self, incident: Incident, auto_camera: bool = True, camera_group: int = 1,
                 camera_index: int = 0, parent=None,
                 gateway_factory: Callable[[], IRacingGateway] = IRacingGateway):
        super().__init__(parent)
        self.incident = incident
        self.auto_camera = auto_camera
        self.camera_group = camera_group
        self.camera_index = camera_index
        self.gateway_factory = gateway_factory
        self._stop = False

    def stop(self) -> None:
        """Cancel a pending replay seek so the window can close promptly."""

        self._stop = True

    def run(self) -> None:
        gateway: IRacingGateway | None = None
        try:
            gateway = self.gateway_factory()
            gateway.connect()
            if not gateway.replay_state().has_replay:
                raise IRacingConnectionError("No replay is loaded in iRacing.")
            target_frame = self.incident.frame
            if target_frame is None:
                target_frame = max(0, round(self.incident.time * 60))
            self.status.emit(f"Seeking to frame {target_frame:,}…")
            gateway.pause()
            gateway.seek_absolute_frame(target_frame)
            state = wait_for_frame(
                gateway, target_frame, stop_requested=lambda: self._stop
            )
            if state is None:
                if self._stop:
                    self.status.emit("Replay jump cancelled.")
                    return
                raise IRacingConnectionError("Timed out while seeking to the selected event.")
            if self.auto_camera:
                try:
                    gateway.set_auto_shot_camera(
                        self.camera_group, self.camera_index, car_idx=self.incident.car_idx
                    )
                except IRacingConnectionError as exc:
                    self.status.emit(
                        f"Auto-shot camera was unavailable ({exc}); using the configured incident camera."
                    )
                    gateway.set_car_camera(self.incident.car_idx, self.camera_group, self.camera_index)
            else:
                gateway.set_car_camera(self.incident.car_idx, self.camera_group, self.camera_index)
            self.done.emit(state)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            if gateway:
                gateway.close()


class SDKScanner(QThread):
    """Telemetry sampler kept for optional, clearly-labelled heuristic analysis."""

    sample_ready = Signal(object)
    status = Signal(str)
    finished_scan = Signal()
    error = Signal(str)

    def __init__(self, poll_hz: int = 15, parent=None, *, seek_to_start: bool = False,
                 playback_speed: int | None = None, restore_position: bool = False,
                 gateway_factory: Callable[[], IRacingGateway] = IRacingGateway,
                 selected_session_nums: set[int] | None = None):
        super().__init__(parent)
        self.poll_hz = max(1, int(poll_hz))
        self.seek_to_start = seek_to_start
        self.playback_speed = playback_speed
        self.restore_position = restore_position
        self.gateway_factory = gateway_factory
        self.selected_session_nums = (
            None if selected_session_nums is None else {int(n) for n in selected_session_nums}
        )
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        gateway: IRacingGateway | None = None
        original_state: ReplayState | None = None
        try:
            gateway = self.gateway_factory()
            gateway.connect()
            original_state = gateway.replay_state()
            if not original_state.has_replay:
                raise IRacingConnectionError("No replay is loaded in iRacing.")

            if self.seek_to_start:
                gateway.pause()
                target_frame = 0
                if self.selected_session_nums:
                    start_session_num = min(self.selected_session_nums)
                    gateway.seek_absolute_frame(0)
                    if wait_for_frame(gateway, 0, stop_requested=lambda: self._stop) is None:
                        raise IRacingConnectionError("Timed out while seeking to the beginning of the replay.")
                    current_session = gateway.replay_state().session_num
                    next_session = getattr(gateway, "next_session", None)
                    if callable(next_session) and current_session != start_session_num:
                        hops = 0
                        while current_session != start_session_num and hops < 64 and not self._stop:
                            prev_frame = gateway.replay_state().frame
                            prev_session = current_session
                            try:
                                next_session()
                            except IRacingConnectionError:
                                break
                            moved_state = None
                            deadline = time.monotonic() + 3.0
                            while time.monotonic() < deadline and not self._stop:
                                st = gateway.replay_state()
                                if st.frame > prev_frame or st.session_num != prev_session:
                                    moved_state = st
                                    break
                                time.sleep(0.05)
                            if moved_state is None:
                                break
                            current_session = moved_state.session_num
                            if current_session == prev_session:
                                break
                            if current_session > start_session_num:
                                break
                            hops += 1
                    target_frame = gateway.replay_state().frame
                    at_session = gateway.replay_state().session_num
                    if at_session == start_session_num:
                        self.status.emit(f"Starting telemetry scan at session S{start_session_num}.")
                    else:
                        self.status.emit(
                            f"Could not jump exactly to session S{start_session_num}; scanning from current replay position with session filter."
                        )
                    # Already positioned by next_session hops; avoid an extra absolute
                    # seek which can jump to an unexpected replay position on some tapes.
                else:
                    gateway.seek_absolute_frame(target_frame)
                    if wait_for_frame(gateway, target_frame, timeout=8.0, tolerance=0,
                                      stop_requested=lambda: self._stop) is None:
                        raise IRacingConnectionError("Timed out while seeking to the beginning of the replay.")
            if self.playback_speed is not None:
                gateway.play(self.playback_speed)
            if self.selected_session_nums is not None:
                if not self.selected_session_nums:
                    self.status.emit("No sessions selected for telemetry hint scan.")
                    return
                self.status.emit("Sampling replay telemetry for selected sessions…")
            else:
                self.status.emit("Sampling replay telemetry…")

            last_frame: int | None = None
            no_progress = 0
            zero_end_polls = 0
            while not self._stop:
                if not gateway.is_connected:
                    raise IRacingConnectionError("Lost connection to iRacing.")
                sample = gateway.telemetry_sample()
                if self.selected_session_nums is None or sample.replay_session_num in self.selected_session_nums:
                    self.sample_ready.emit(sample)

                if sample.frame_end > 0 and sample.frame >= sample.frame_end - 1:
                    self.status.emit("Reached end of replay.")
                    break
                if last_frame is not None and sample.frame == last_frame:
                    no_progress += 1
                else:
                    no_progress = 0
                last_frame = sample.frame
                if no_progress > self.poll_hz * 12:
                    if self.playback_speed is None:
                        self.status.emit("Replay is not advancing. Press Play in iRacing to continue scanning.")
                        no_progress = 0
                    else:
                        raise IRacingConnectionError("Replay did not advance after a playback command.")
                time.sleep(1.0 / self.poll_hz)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            if gateway:
                try:
                    if self.restore_position and original_state is not None:
                        gateway.pause()
                        gateway.seek_absolute_frame(original_state.frame)
                        wait_for_frame(gateway, original_state.frame, timeout=3.0)
                        if original_state.is_playing and not self._stop:
                            gateway.play()
                    elif self.playback_speed is not None:
                        gateway.pause()
                except Exception:
                    pass
                gateway.close()
            self.finished_scan.emit()


class TelemetryHintScanner(SDKScanner):
    """Scan a replay from the start for optional non-official candidate events."""

    def __init__(self, poll_hz: int = 20, playback_speed: int = 1, parent=None,
                 gateway_factory: Callable[[], IRacingGateway] = IRacingGateway,
                 selected_session_nums: set[int] | None = None):
        super().__init__(
            poll_hz=poll_hz,
            parent=parent,
            seek_to_start=True,
            playback_speed=max(1, int(playback_speed)),
            restore_position=True,
            gateway_factory=gateway_factory,
            selected_session_nums=selected_session_nums,
        )
