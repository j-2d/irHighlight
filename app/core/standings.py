from __future__ import annotations

from typing import Any

from .models import LeadChange, StandingRow, StandingSnapshot


def _read(gateway: Any, key: str, default: Any) -> Any:
    """Read an SDK variable through the gateway's defensive value() path."""

    method = getattr(gateway, "value", None)
    if callable(method):
        try:
            return method(key, default)
        except Exception:
            return default
    try:
        result = gateway[key]
    except Exception:
        return default
    return default if result is None else result


def _as_list(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    try:
        return list(raw)
    except TypeError:
        return []


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class StandingsSampler:
    """Sample standings from one gateway and detect confirmed lead changes.

    ``CarIdxPosition`` is the authoritative order, with ``CarIdxLap``,
    ``CarIdxLapCompleted`` and ``CarIdxLapDistPct`` used as a line-corrected
    cross-check and for a rough gap estimate. A replay can briefly report a
    different leader at a start/finish crossing (lap count advances before the
    distance percentage wraps), so every identity change needs two consecutive
    identical readings before it is emitted.
    """

    def __init__(self, confirmations: int = 2) -> None:
        self.confirmations = max(2, int(confirmations))
        self.current_leader: int | None = None
        self._candidate: int | None = None
        self._candidate_count = 0

    @staticmethod
    def _distance(index: int, laps: list[Any], completed: list[Any], pct: list[Any]) -> float:
        lap = _number(completed[index], 0.0) if index < len(completed) else 0.0
        if lap <= 0 and index < len(laps):
            lap = _number(laps[index], 0.0)
        fraction = _number(pct[index], 0.0) if index < len(pct) else 0.0
        return lap + max(0.0, min(1.0, fraction))

    def sample(
        self,
        gateway: Any,
        driver_names: dict[int, str] | None = None,
        *,
        frame_offset: int = 0,
        max_rows: int = 0,
    ) -> StandingSnapshot | None:
        """Return one snapshot, or None when no row has a usable name/position."""

        positions = _as_list(_read(gateway, "CarIdxPosition", []))
        pct = _as_list(_read(gateway, "CarIdxLapDistPct", []))
        laps = _as_list(_read(gateway, "CarIdxLap", []))
        completed = _as_list(_read(gateway, "CarIdxLapCompleted", []))
        names = driver_names or {}
        rows: list[tuple[StandingRow, float]] = []
        for car_idx, raw_position in enumerate(positions):
            position = int(_number(raw_position, 0.0))
            if position <= 0:
                continue
            name = str(names.get(car_idx, "")).strip()
            if not name or name.lower() == "unknown":
                continue
            distance = self._distance(car_idx, laps, completed, pct)
            rows.append((StandingRow(car_idx, position, name), distance))

        if not rows:
            return None
        # Ties (bad raw positions) are broken by line-corrected distance.
        rows.sort(key=lambda item: (item[0].position, -item[1], item[0].car_idx))
        leader_distance = max(distance for _row, distance in rows)
        limit = max(0, int(max_rows)) or len(rows)
        ordered = [
            StandingRow(
                row.car_idx,
                row.position,
                row.driver_name,
                # Rough approximation: a lap is assumed to be a minute. The
                # renderer only uses it as a hint, never for cue timing.
                gap_seconds=round(max(0.0, (leader_distance - distance) * 60.0), 2),
            )
            for row, distance in rows[:limit]
        ]
        frame = int(_number(_read(gateway, "ReplayFrameNum", 0))) - max(0, int(frame_offset))
        replay_time = _number(_read(gateway, "ReplaySessionTime", 0.0))
        return StandingSnapshot(max(0, frame), replay_time, ordered)

    def feed(self, snapshot: StandingSnapshot) -> LeadChange | None:
        """Confirm the leader across samples and emit a change once per switch."""

        if not snapshot.rows:
            return None
        leader = snapshot.rows[0].car_idx
        if self.current_leader == leader:
            self._candidate = None
            self._candidate_count = 0
            return None
        if self._candidate != leader:
            self._candidate = leader
            self._candidate_count = 1
            if self.current_leader is None:
                # The first leader is state, not a change, but still needs to
                # survive a second reading before it becomes state.
                return None
            return None
        self._candidate_count += 1
        if self._candidate_count < self.confirmations:
            return None
        previous = self.current_leader
        self.current_leader = leader
        self._candidate = None
        self._candidate_count = 0
        if previous is None:
            return None
        return LeadChange(
            frame=snapshot.frame,
            replay_time=snapshot.replay_time,
            new_leader_idx=leader,
            previous_leader_idx=previous,
            snapshot=snapshot,
        )
