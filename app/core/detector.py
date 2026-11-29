from __future__ import annotations

from .event_identity import PROVENANCE_CANDIDATE, make_event_id
from .models import TelemetrySample, Incident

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

    def __init__(self, driver_names: dict[int, str] | None = None):
        self.previous: TelemetrySample | None = None
        self.events: list[Incident] = []
        self.last_event_by_key: dict[str, float] = {}
        self.driver_names = dict(driver_names or {})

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
            # incident event log. The primary scanner uses replay markers for
            # official replay incidents.
            if s.player_incidents > p.player_incidents:
                self._add(s, "Player incident count", "High",
                           f"Player incident count increased {p.player_incidents} → {s.player_incidents}",
                           s.player_car_idx, cooldown=1.0, source="Player telemetry")

            # Off-track transitions for any car whose per-car surface array is populated.
            for idx, surface in enumerate(s.car_track_surfaces):
                old = p.car_track_surfaces[idx] if idx < len(p.car_track_surfaces) else None
                if surface == SURFACE_OFF_TRACK and old != SURFACE_OFF_TRACK:
                    self._add(s, "Off-track", "Low", "Car left the racing surface", idx, cooldown=8.0)

            # Player-only dynamic channels: only infer spin when moving at racing speed.
            if s.speed_mps > 12.0 and abs(s.yaw_rate) > 1.15 and abs(p.yaw_rate) <= 1.15:
                self._add(s, "Spin", "Medium", f"High yaw rate ({s.yaw_rate:.2f} rad/s)",
                          s.player_car_idx, cooldown=12.0)

            # Hard longitudinal/lateral acceleration is a crash/contact candidate, not proof.
            peak_g = max(abs(s.lat_accel), abs(s.long_accel)) / 9.80665
            if s.speed_mps > 8.0 and peak_g >= 3.0:
                self._add(s, "Possible crash", "High", f"Acceleration spike ({peak_g:.1f} g)",
                          s.player_car_idx, cooldown=8.0)

            # Close longitudinal lap-distance gaps are only a proximity hint. No lateral
            # separation is available here, so avoid calling these confirmed near misses.
            pct = s.car_lap_dist_pct
            active = [i for i, v in enumerate(pct) if isinstance(v, (int, float)) and v >= 0]
            close_pair = None
            for pos, a in enumerate(active):
                for b in active[pos + 1:]:
                    gap = abs(pct[a] - pct[b])
                    gap = min(gap, 1.0 - gap)
                    if 0 < gap < 0.00035:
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
