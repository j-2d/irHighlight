from __future__ import annotations

from .event_identity import PROVENANCE_CANDIDATE, make_event_id
from .models import TelemetrySample, Incident
from .settings import DEFAULT_CANDIDATE_THRESHOLDS

def _trk_loc_value(name: str, fallback: int) -> int:
    """Read an irsdk_TrkLoc constant, falling back when pyirsdk is unavailable."""

    try:
        import irsdk  # type: ignore[import-not-found]
    except ImportError:
        return fallback
    enum = getattr(irsdk, "TrkLoc", None)
    if enum is None:
        return fallback
    try:
        return int(getattr(enum, name, fallback))
    except (TypeError, ValueError):
        return fallback


# iRacing track-location values from the SDK's irsdk_TrkLoc enum. Pit-stall
# entry is a distinct value (in_pit_stall) and must not be treated as off-track.
SURFACE_OFF_TRACK = _trk_loc_value("off_track", 0)
SURFACE_ON_TRACK = _trk_loc_value("on_track", 3)


def _candidate_discriminator(car_idx: int | None, car_idx_b: int | None) -> str:
    """Stable car-index tiebreaker for Candidates sharing tape/frame/kind."""

    primary = "none" if car_idx is None else str(car_idx)
    secondary = "none" if car_idx_b is None else str(car_idx_b)
    return f"car-{primary}:{secondary}"


class IncidentDetector:
    """Conservative candidate detector. Every generated event should be reviewed."""

    def __init__(
        self,
        driver_names: dict[int, str] | None = None,
        thresholds: dict[str, float | int] | None = None,
    ):
        self.previous: TelemetrySample | None = None
        self.events: list[Incident] = []
        self.last_event_by_key: dict[str, float] = {}
        self.driver_names = dict(driver_names or {})
        # Merge supplied limits over the defaults; missing kinds keep their
        # default behaviour. Thresholds never enter Event identity.
        self.thresholds = DEFAULT_CANDIDATE_THRESHOLDS.copy()
        if thresholds:
            for key, value in thresholds.items():
                if key in self.thresholds:
                    self.thresholds[key] = value
        # Consecutive off-track samples per car, and the cars that already
        # produced a Candidate for the current off-track episode.
        self._offtrack_samples: dict[int, int] = {}
        self._offtrack_reported: set[int] = set()

    def _add(self, sample, kind, severity, description, car_idx=None, cooldown=4.0,
             source="Telemetry heuristic", car_idx_b: int | None = None):
        key = f"{sample.replay_session_num}:{kind}:{car_idx}:{car_idx_b}"
        if sample.replay_time - self.last_event_by_key.get(key, -1e9) < cooldown:
            return
        self.last_event_by_key[key] = sample.replay_time
        event = Incident(
            time=sample.replay_time,
            kind=kind,
            severity=severity,
            description=description,
            car_idx=car_idx,
            car_idx_b=car_idx_b,
            driver_name=(self.driver_names.get(car_idx, "") if car_idx is not None else ""),
            frame=sample.frame,
            session_num=sample.replay_session_num,
            source=source,
            provenance=PROVENANCE_CANDIDATE,
            replay_tape_id=sample.replay_tape_id,
            event_id=make_event_id(
                sample.replay_tape_id, sample.frame, kind,
                _candidate_discriminator(car_idx, car_idx_b),
            ),
        )
        self.events.append(event)

    def feed(self, s: TelemetrySample):
        p = self.previous
        if p is not None:
            # This is the player's running incident counter, not a session-wide
            # incident log. Replay markers come from the Replay marker scan.
            if (s.player_incidents - p.player_incidents
                    >= self.thresholds["player_incident"]):
                self._add(s, "Player incident count", "High",
                           f"Player incident count increased {p.player_incidents} → {s.player_incidents}",
                           s.player_car_idx, cooldown=1.0, source="Player telemetry")

            # Any car whose per-car surface array is populated can produce an
            # Off-track Candidate once it reaches the consecutive-sample limit.
            # Pit-stall entry is a different surface value and resets the count.
            for idx, surface in enumerate(s.car_track_surfaces):
                if surface != SURFACE_OFF_TRACK:
                    self._offtrack_samples.pop(idx, None)
                    self._offtrack_reported.discard(idx)
                    continue
                count = self._offtrack_samples.get(idx, 0) + 1
                self._offtrack_samples[idx] = count
                if (count >= self.thresholds["offtrack"]
                        and idx not in self._offtrack_reported):
                    self._add(s, "Off-track", "Low", "Car left the racing surface", idx, cooldown=8.0)
                    self._offtrack_reported.add(idx)

            # Player-only dynamic channels: only infer spin when moving at racing speed.
            spin_threshold = self.thresholds["spin"]
            if (s.speed_mps > 12.0 and abs(s.yaw_rate) > spin_threshold
                    and abs(p.yaw_rate) <= spin_threshold):
                self._add(s, "Spin", "Medium", f"High yaw rate ({s.yaw_rate:.2f} rad/s)",
                          s.player_car_idx, cooldown=12.0)

            # Hard longitudinal/lateral acceleration is a possible crash Candidate, not proof.
            peak_g = max(abs(s.lat_accel), abs(s.long_accel)) / 9.80665
            if s.speed_mps > 8.0 and peak_g >= self.thresholds["crash"]:
                self._add(s, "Possible crash", "High", f"Acceleration spike ({peak_g:.1f} g)",
                          s.player_car_idx, cooldown=8.0)

            # Close longitudinal lap-distance gaps are only a proximity Candidate.
            # No lateral separation is available here, so avoid claiming a confirmed near miss.
            pct = s.car_lap_dist_pct
            active = [i for i, v in enumerate(pct) if isinstance(v, (int, float)) and v >= 0]
            close_pair = None
            for pos, a in enumerate(active):
                for b in active[pos + 1:]:
                    gap = abs(pct[a] - pct[b])
                    gap = min(gap, 1.0 - gap)
                    if 0 < gap < self.thresholds["near_miss"]:
                        close_pair = (a, b, gap)
                        break
                if close_pair:
                    break
            if close_pair:
                a, b, gap = close_pair
                self._add(s, "Near-miss candidate", "Low",
                          f"Cars {a} and {b} have a very small longitudinal track gap ({gap:.5f} lap); review visually",
                          a, cooldown=15.0, car_idx_b=b)

        self.previous = s
        return self.events
