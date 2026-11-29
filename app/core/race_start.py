from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QThread, Signal

from .event_identity import PROVENANCE_RACE_START, make_event_id
from .models import Incident, ReplayState, TelemetrySample
from .sdk_client import IRacingConnectionError, IRacingGateway, wait_for_frame


RACE_START_SOURCE = "Race start detector"
RACE_START_KIND = "Race start"


@dataclass
class ManualRaceStart:
    frame: int
    session_num: int | None = None
    session_time: float | None = None
    lap_dist_pct: float | None = None


@dataclass
class ManualRaceCorner:
    frame: int | None = None
    lap_dist_pct: float | None = None
    seconds_after_start: float | None = None


def _clamp_frame(frame: int, total_frames: int | None) -> int:
    frame = max(0, int(frame))
    if total_frames and total_frames > 0:
        frame = min(frame, max(0, total_frames - 1))
    return frame


def _lap_dist_delta(start: float | None, current: float | None) -> float | None:
    if start is None or current is None:
        return None
    try:
        delta = float(current) - float(start)
    except (TypeError, ValueError):
        return None
    if delta < -0.5:
        delta += 1.0
    return delta


def detect_race_start(
    samples: list[TelemetrySample],
    *,
    session_types: dict[int, str] | None = None,
    manual: ManualRaceStart | None = None,
) -> dict[str, Any] | None:
    if manual is not None:
        return {
            "frame": max(0, int(manual.frame)),
            "session_num": manual.session_num,
            "session_time": manual.session_time,
            "lap_dist_pct": manual.lap_dist_pct,
            "confidence": 1.0,
            "basis": "manual",
            "evidence": {"manual": True},
        }

    if not samples:
        return None
    session_types = session_types or {}
    race_sessions = {
        num for num, name in session_types.items() if "race" in str(name).lower()
    }

    # Prefer race session samples when session metadata is available.
    candidates = [s for s in samples if not race_sessions or s.replay_session_num in race_sessions]
    if not candidates:
        candidates = list(samples)

    baseline_speed = min((s.speed_mps for s in candidates[:20]), default=0.0)
    moving_seen = False
    for idx, sample in enumerate(candidates):
        if sample.speed_mps > 5.0:
            moving_seen = True
        if not moving_seen:
            continue
        # Simple, confidence-gated heuristic: sustained movement above low speed
        # after early samples, near lap start when available.
        prev = candidates[max(0, idx - 2): idx + 1]
        if len(prev) < 2:
            continue
        avg_speed = sum(p.speed_mps for p in prev) / len(prev)
        if avg_speed < 8.0:
            continue
        lap_pct = None
        player_idx = sample.player_car_idx
        if 0 <= player_idx < len(sample.car_lap_dist_pct):
            try:
                lap_pct = float(sample.car_lap_dist_pct[player_idx])
            except (TypeError, ValueError):
                lap_pct = None
        if lap_pct is not None and lap_pct > 0.20:
            continue
        confidence = 0.55
        if lap_pct is not None and lap_pct <= 0.05:
            confidence += 0.2
        if avg_speed >= 15.0:
            confidence += 0.15
        if baseline_speed < 3.0:
            confidence += 0.05
        if confidence < 0.7:
            continue
        return {
            "frame": max(0, int(sample.frame)),
            "session_num": sample.replay_session_num,
            "session_time": sample.replay_time,
            "lap_dist_pct": lap_pct,
            "confidence": min(0.95, confidence),
            "basis": "auto",
            "evidence": {
                "avg_speed_mps": avg_speed,
                "baseline_speed_mps": baseline_speed,
                "lap_dist_pct": lap_pct,
            },
        }
    return None


def detect_first_corner(
    samples: list[TelemetrySample],
    *,
    start_frame: int,
    start_lap_dist_pct: float | None = None,
    manual: ManualRaceCorner | None = None,
    search_seconds: float = 90.0,
) -> dict[str, Any] | None:
    if manual is not None:
        if manual.frame is not None:
            return {
                "frame": max(0, int(manual.frame)),
                "confidence": 1.0,
                "basis": "manual_frame",
                "evidence": {"manual": True},
            }
        if manual.seconds_after_start is not None:
            frame = max(0, int(start_frame + float(manual.seconds_after_start) * 60))
            return {
                "frame": frame,
                "confidence": 1.0,
                "basis": "manual_seconds_after_start",
                "evidence": {"seconds_after_start": float(manual.seconds_after_start)},
            }
        if manual.lap_dist_pct is not None:
            target = float(manual.lap_dist_pct)
            for sample in samples:
                if sample.frame < start_frame:
                    continue
                player_idx = sample.player_car_idx
                if 0 <= player_idx < len(sample.car_lap_dist_pct):
                    try:
                        pct = float(sample.car_lap_dist_pct[player_idx])
                    except (TypeError, ValueError):
                        continue
                    delta = _lap_dist_delta(start_lap_dist_pct, pct)
                    if pct >= target or (delta is not None and delta >= target - (start_lap_dist_pct or 0.0)):
                        return {
                            "frame": max(0, int(sample.frame)),
                            "lap_dist_pct": pct,
                            "confidence": 1.0,
                            "basis": "manual_lap_pct",
                            "evidence": {"target_lap_dist_pct": target, "lap_dist_pct": pct},
                        }
            return None

    if not samples:
        return None
    start_time = None
    for sample in samples:
        if sample.frame >= start_frame:
            start_time = sample.replay_time
            break
    if start_time is None:
        return None

    sustained = 0
    for sample in samples:
        if sample.frame < start_frame:
            continue
        if sample.replay_time - start_time < 2.5:
            continue
        if sample.replay_time - start_time > max(10.0, float(search_seconds)):
            break
        if sample.speed_mps < 12.0:
            sustained = 0
            continue
        braking = sample.long_accel <= -2.5
        turning = abs(sample.yaw_rate) >= 0.18 or abs(sample.lat_accel) >= 2.5
        if braking and turning:
            sustained += 1
        else:
            sustained = max(0, sustained - 1)
        if sustained >= 3:
            player_idx = sample.player_car_idx
            lap_pct = None
            if 0 <= player_idx < len(sample.car_lap_dist_pct):
                try:
                    lap_pct = float(sample.car_lap_dist_pct[player_idx])
                except (TypeError, ValueError):
                    lap_pct = None
            return {
                "frame": max(0, int(sample.frame)),
                "lap_dist_pct": lap_pct,
                "confidence": 0.72,
                "basis": "heuristic",
                "evidence": {
                    "speed_mps": sample.speed_mps,
                    "yaw_rate": sample.yaw_rate,
                    "lat_accel": sample.lat_accel,
                    "long_accel": sample.long_accel,
                    "lap_dist_pct": lap_pct,
                },
            }
    return None


def build_race_start_incident(
    *,
    start: dict[str, Any],
    corner: dict[str, Any] | None,
    pre_roll: float,
    post_roll: float,
    camera_group: int,
    camera_index: int,
    handoff: str,
    source: str = RACE_START_SOURCE,
    replay_tape_id: str = "",
) -> Incident:
    start_frame = max(0, int(start.get("frame", 0)))
    corner_frame = None
    if corner and corner.get("frame") is not None:
        corner_frame = max(start_frame, int(corner["frame"]))
    end_frame = corner_frame if corner_frame is not None else start_frame + round(max(0.0, post_roll) * 60)
    post_roll_seconds = max(0.0, (end_frame - start_frame) / 60.0)

    metadata: dict[str, Any] = {
        "race_start": {
            "start": start,
            "corner": corner,
            "detection_confidence": start.get("confidence"),
            "corner_confidence": (corner or {}).get("confidence") if corner else None,
        },
        "camera_plan": {
            "start_camera": {"group": max(1, int(camera_group)), "camera_index": max(0, int(camera_index))},
            "handoff": handoff,
            "handoff_trigger": {"frame": corner_frame} if corner_frame is not None else None,
            "handoff_camera": {"group": max(1, int(camera_group)), "camera_index": max(0, int(camera_index))},
            "post_roll_seconds": post_roll_seconds,
        },
    }
    description_bits = [f"Race start detected ({start.get('basis', 'auto')})."]
    if corner_frame is not None:
        description_bits.append(f"Handoff at frame {corner_frame:,} ({(corner or {}).get('basis', 'heuristic')}).")
    else:
        description_bits.append("No first-corner trigger found; using post-roll end.")
    event_id = make_event_id(replay_tape_id, start_frame, RACE_START_KIND)
    return Incident(
        time=float(start.get("session_time") or 0.0),
        frame=start_frame,
        session_num=start.get("session_num"),
        car_idx=None,
        kind=RACE_START_KIND,
        description=" ".join(description_bits),
        source=source,
        provenance=PROVENANCE_RACE_START,
        replay_tape_id=replay_tape_id,
        event_id=event_id,
        metadata=metadata,
    )


class RaceStartScanner(QThread):
    status = Signal(str)
    progress = Signal(int, int)
    incident_found = Signal(object)
    scan_complete = Signal(object)
    finished_scan = Signal()
    error = Signal(str)

    def __init__(
        self,
        *,
        pre_roll: float = 12.0,
        post_roll: float = 8.0,
        search_seconds: float = 90.0,
        playback_speed: int = 16,
        auto_detect: bool = True,
        manual_start: ManualRaceStart | None = None,
        manual_corner: ManualRaceCorner | None = None,
        camera_group: int = 1,
        camera_index: int = 0,
        handoff: str = "incident_auto_shot",
        parent=None,
        gateway_factory=IRacingGateway,
    ):
        super().__init__(parent)
        self.pre_roll = max(0.0, float(pre_roll))
        self.post_roll = max(0.0, float(post_roll))
        self.search_seconds = max(10.0, float(search_seconds))
        self.playback_speed = max(1, int(playback_speed))
        self.auto_detect = bool(auto_detect)
        self.manual_start = manual_start
        self.manual_corner = manual_corner
        self.camera_group = max(1, int(camera_group))
        self.camera_index = max(0, int(camera_index))
        self.handoff = handoff
        self.gateway_factory = gateway_factory
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    @staticmethod
    def _emit_scan_complete(worker: "RaceStartScanner", events: list[Incident], cancelled: bool) -> None:
        try:
            worker.scan_complete.emit((events, cancelled))
        except TypeError:
            worker.scan_complete.emit(events)

    def _collect_samples(self, gateway: IRacingGateway, start_frame: int) -> list[TelemetrySample]:
        samples: list[TelemetrySample] = []
        last_frame = -1
        no_progress = 0
        start_time = None
        gateway.pause()
        gateway.seek_absolute_frame(start_frame)
        if wait_for_frame(gateway, start_frame, timeout=8.0, stop_requested=lambda: self._stop) is None:
            if self._stop:
                return samples
            raise IRacingConnectionError("Timed out seeking to race-start scan position.")
        gateway.play(self.playback_speed)
        while not self._stop:
            sample = gateway.telemetry_sample()
            samples.append(sample)
            if start_time is None:
                start_time = sample.replay_time
            if sample.frame != last_frame:
                last_frame = sample.frame
                no_progress = 0
            else:
                no_progress += 1
            elapsed = sample.replay_time - (start_time or sample.replay_time)
            if elapsed >= self.search_seconds:
                break
            if sample.frame_end == 0 and sample.frame > start_frame:
                break
            if no_progress > 40:
                break
            if len(samples) % 10 == 0:
                self.progress.emit(min(99, len(samples)), 100)
            self.msleep(50)
        gateway.pause()
        return samples

    def run(self) -> None:
        gateway = None
        events: list[Incident] = []
        cancelled = False
        original_state: ReplayState | None = None
        try:
            gateway = self.gateway_factory()
            gateway.connect()
            original_state = gateway.replay_state()
            if not original_state.has_replay:
                raise IRacingConnectionError("No replay is loaded in iRacing.")

            session_types = {}
            try:
                session_types = gateway.session_types() or {}
            except Exception:
                session_types = {}

            start_frame = 0
            if self.manual_start is not None:
                start_frame = max(0, int(self.manual_start.frame))
            self.status.emit("Scanning for race start...")
            samples = self._collect_samples(gateway, start_frame=start_frame)
            if self._stop:
                cancelled = True
                self._emit_scan_complete(self, events, cancelled)
                self.finished_scan.emit()
                return
            start = detect_race_start(samples, session_types=session_types, manual=self.manual_start)
            if start is None and not self.auto_detect:
                self.status.emit("Race start not marked; set a manual start frame.")
            if start is None:
                self.status.emit("Race start not detected; mark start frame manually.")
                self._emit_scan_complete(self, events, cancelled)
                self.finished_scan.emit()
                return

            start_frame = _clamp_frame(int(start["frame"]), original_state.total_frames)
            start["frame"] = start_frame
            corner = detect_first_corner(
                samples,
                start_frame=start_frame,
                start_lap_dist_pct=start.get("lap_dist_pct"),
                manual=self.manual_corner,
                search_seconds=self.search_seconds,
            )
            if corner is None:
                self.status.emit("First corner not confidently detected; using post-roll end or manual trigger.")
            event = build_race_start_incident(
                start=start,
                corner=corner,
                pre_roll=self.pre_roll,
                post_roll=self.post_roll,
                camera_group=self.camera_group,
                camera_index=self.camera_index,
                handoff=self.handoff,
                replay_tape_id=original_state.tape_id,
            )
            events.append(event)
            self.incident_found.emit(event)
            self.progress.emit(100, 100)
            self.status.emit("Race start event ready.")
            self._emit_scan_complete(self, events, cancelled)
        except Exception as exc:
            self.error.emit(str(exc))
            self._emit_scan_complete(self, events, cancelled or self._stop)
        finally:
            if gateway:
                try:
                    if original_state is not None:
                        gateway.pause()
                        gateway.seek_absolute_frame(original_state.frame)
                        wait_for_frame(gateway, original_state.frame, timeout=3.0)
                        if original_state.is_playing and not self._stop:
                            gateway.play()
                except Exception:
                    pass
                gateway.close()
            self.finished_scan.emit()
