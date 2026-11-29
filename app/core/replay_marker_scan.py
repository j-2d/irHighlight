"""Deep Replay marker scan behind one narrow, GUI-facing seam.

The GUI sees a single worker that emits accepted Replay marker Events as soon
as fallback rejection no longer applies, then finishes with exactly one
completion record. iRacing's five-second fallback steps, nudge retries, pending
emission, Session hopping and Replay tape position restore all stay inside this
module; none of them is a signal or a constructor knob at the GUI-facing seam.

The production ``IRacingGateway`` adapter is created internally through the
protected module seam ``_gateway_factory``. Tests replace that seam (and the
module clock) with fakes; the GUI never passes a gateway factory in.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from PySide6.QtCore import QThread, Signal

from .event_identity import PROVENANCE_REPLAY_MARKER, make_event_id
from .models import Incident, ReplayState
from .sdk_client import IRacingConnectionError, IRacingGateway, driver_name

# Canonical stop reasons. A completion record carries exactly one of these.
STOP_END_OF_TAPE = "end-of-tape"
STOP_FALLBACK_STOP = "fallback-stop"
STOP_LIMIT_REACHED = "limit-reached"
STOP_CANCELLED = "cancelled"
STOP_ERROR = "error"
STOP_REASONS = (
    STOP_END_OF_TAPE,
    STOP_FALLBACK_STOP,
    STOP_LIMIT_REACHED,
    STOP_CANCELLED,
    STOP_ERROR,
)

# Internal timing constants. They are deliberately not constructor knobs on
# the GUI-facing worker.
MAX_MARKERS = 2000
COMMAND_TIMEOUT = 8.0
NO_PROGRESS_TIMEOUT = 4.0
PAUSE_TIMEOUT = 2.0
INFO_RETRY_SECONDS = 1.5
NUDGE_RETRIES = 5
MAX_SESSION_HOPS = 64
POLL_SECONDS = 0.05

# iRacing's replay "next incident" search advances the play head by five
# seconds when no marker exists ahead of it. A long run of identical 5 s steps
# is that fallback, not a set of Replay markers.
FALLBACK_STEP_SECONDS = 5.0
FALLBACK_STEP_TOLERANCE = 0.25
FALLBACK_STEP_RUN = 5
# Markers are held back briefly so a fallback step can be retracted before it
# ever crosses the seam.
PENDING_RUNWAY = FALLBACK_STEP_RUN
MARKER_KIND = "Replay incident marker"
MARKER_SOURCE = "iRacing replay marker"


@dataclass(frozen=True)
class ReplayMarkerScanResult:
    """The single record emitted when a deep Replay marker scan finishes.

    ``sessions_considered`` holds the Session numbers in scope for the scan
    (the selected Sessions, or the non-practice/non-qualifying Sessions in the
    tape) together with the Sessions of the markers that were emitted.
    ``error`` is populated only for ``stop_reason == STOP_ERROR``.
    """

    stop_reason: str
    sessions_considered: tuple[int, ...] = ()
    error: str = ""


class _Clock(Protocol):
    """Timing seam used by the internal wait helpers."""

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class _SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


_clock: _Clock = _SystemClock()


def _gateway_factory() -> Any:
    """Protected seam: build the production gateway adapter for a scan."""

    return IRacingGateway()


def _wait_for_frame(
    gateway: Any,
    target_frame: int,
    *,
    timeout: float,
    tolerance: int,
    clock: _Clock,
    should_stop: Callable[[], bool],
) -> ReplayState | None:
    deadline = clock.monotonic() + max(0.1, timeout)
    while clock.monotonic() < deadline:
        if should_stop():
            return None
        state = gateway.replay_state()
        if abs(state.frame - target_frame) <= tolerance:
            return state
        clock.sleep(POLL_SECONDS)
    return None


def _wait_for_next_frame(
    gateway: Any,
    before_frame: int,
    *,
    timeout: float,
    clock: _Clock,
    should_stop: Callable[[], bool],
) -> ReplayState | None:
    """Wait for a forward move, but fail fast on a repeated marker."""

    deadline = clock.monotonic() + max(0.1, timeout)
    while clock.monotonic() < deadline and not should_stop():
        state = gateway.replay_state()
        if state.frame > before_frame:
            return state
        clock.sleep(POLL_SECONDS)
    return None


def _wait_until_paused(
    gateway: Any, *, clock: _Clock, should_stop: Callable[[], bool]
) -> ReplayState | None:
    """Issue pause and verify the replay actually stopped advancing."""

    if should_stop():
        return None
    state = gateway.replay_state()
    if not state.is_playing:
        return state
    gateway.pause()
    deadline = clock.monotonic() + PAUSE_TIMEOUT
    while True:
        if should_stop():
            return None
        state = gateway.replay_state()
        if not state.is_playing:
            return state
        if clock.monotonic() >= deadline:
            return None
        clock.sleep(POLL_SECONDS)


def _nudge_forward(
    gateway: Any, frame: int, *, clock: _Clock, should_stop: Callable[[], bool]
) -> int | None:
    """Step one frame past a stuck marker so the next search can advance."""

    target = frame + 1
    try:
        relative_seek = getattr(gateway, "seek_relative_frame", None)
        if callable(relative_seek):
            relative_seek(1)
        else:
            gateway.seek_absolute_frame(target)
    except IRacingConnectionError:
        return None
    deadline = clock.monotonic() + PAUSE_TIMEOUT
    while clock.monotonic() < deadline and not should_stop():
        state = gateway.replay_state()
        if state.frame >= target:
            return state.frame
        clock.sleep(POLL_SECONDS)
    return None


def _read_mapping(gateway: Any, name: str) -> dict[Any, Any]:
    """Read an optional dictionary from a gateway/test double without failing."""

    method = getattr(gateway, name, None)
    if not callable(method):
        return {}
    try:
        value = method()
    except Exception:
        return {}
    return dict(value) if isinstance(value, dict) else {}


def _int_key_map(value: dict[Any, Any]) -> dict[int, str]:
    """Coerce optional metadata keys/labels without failing on odd entries."""

    result: dict[int, str] = {}
    for key, label in value.items():
        try:
            result[int(key)] = str(label)
        except (TypeError, ValueError):
            continue
    return result


def _session_map(
    session_types: dict[int, str], session_options: list[dict[str, Any]]
) -> dict[int, str]:
    """Merge SessionInfo types with session options for scope reporting."""

    merged = dict(session_types)
    for option in session_options:
        try:
            num = int(option.get("num"))
        except (TypeError, ValueError):
            continue
        name = str(option.get("session_type") or option.get("session_name") or "").strip()
        if name and num not in merged:
            merged[num] = name
    return merged


def _hop_to_session(
    gateway: Any,
    target_session: int,
    *,
    clock: _Clock,
    should_stop: Callable[[], bool],
) -> None:
    """Jump toward the first selected Session before scanning from frame 0."""

    next_session = getattr(gateway, "next_session", None)
    if not callable(next_session):
        return
    current = gateway.replay_state()
    if current.session_num == target_session:
        return
    hops = 0
    while current.session_num != target_session and hops < MAX_SESSION_HOPS and not should_stop():
        prev_frame = current.frame
        prev_session = current.session_num
        try:
            next_session()
        except IRacingConnectionError:
            break
        moved = _wait_for_next_frame(
            gateway, prev_frame, timeout=3.0, clock=clock, should_stop=should_stop
        )
        if moved is None:
            break
        current = moved
        if current.session_num == prev_session:
            break
        if current.session_num > target_session:
            # next_session skipped the target (e.g. an empty Session); rely on
            # the Session filter instead of hopping past it.
            break
        hops += 1


def _restore_position(
    gateway: Any, original_state: ReplayState | None, *, clock: _Clock,
    should_stop: Callable[[], bool],
) -> None:
    """Return the Replay tape to the position it had before the scan."""

    try:
        if original_state is not None:
            gateway.pause()
            gateway.seek_absolute_frame(original_state.frame)
            _wait_for_frame(
                gateway,
                original_state.frame,
                timeout=3.0,
                tolerance=2,
                clock=clock,
                should_stop=should_stop,
            )
            if original_state.is_playing and not should_stop():
                gateway.play()
        else:
            gateway.pause()
    except Exception:
        pass


def _build_marker(state: ReplayState, tape_id: str, driver_names: dict[int, str]) -> Incident:
    """Build one accepted Replay marker Event from an iRacing search hit."""

    try:
        camera_car_idx = int(getattr(state, "camera_car_idx", -1))
    except (TypeError, ValueError):
        camera_car_idx = -1
    car_idx = camera_car_idx if camera_car_idx >= 0 else None
    return Incident(
        time=state.session_time,
        frame=state.frame,
        session_num=state.session_num,
        car_idx=car_idx,
        driver_name=(driver_name(car_idx, driver_names) if car_idx is not None else ""),
        kind=MARKER_KIND,
        description=(
            f"iRacing replay incident marker at frame {state.frame:,}. "
            "Review the clip to determine the incident type."
        ),
        source=MARKER_SOURCE,
        provenance=PROVENANCE_REPLAY_MARKER,
        replay_tape_id=tape_id,
        event_id=make_event_id(tape_id, state.frame, MARKER_KIND),
    )


def scan_replay_markers(
    gateway: Any,
    *,
    on_marker: Callable[[Incident], None],
    should_stop: Callable[[], bool] | None = None,
    clock: _Clock | None = None,
    max_markers: int = MAX_MARKERS,
    selected_session_nums: set[int] | None = None,
) -> ReplayMarkerScanResult:
    """Run the deep scan against one gateway and report how it stopped.

    This is the internal implementation behind the GUI-facing worker. Every
    accepted marker is passed to ``on_marker`` as soon as the pending runway
    clears it; fallback steps are retracted before they reach the callback.
    """

    clock = clock if clock is not None else _clock
    should_stop = should_stop if should_stop is not None else (lambda: False)
    cap = max(1, int(max_markers))
    considered: set[int] = set()
    original_state: ReplayState | None = None

    def result(stop_reason: str, error: str = "") -> ReplayMarkerScanResult:
        return ReplayMarkerScanResult(stop_reason, tuple(sorted(considered)), error)

    def note_session(event: Incident) -> None:
        if event.session_num is not None:
            considered.add(int(event.session_num))

    try:
        if should_stop():
            return result(STOP_CANCELLED)

        gateway.connect()
        driver_names = _int_key_map(_read_mapping(gateway, "driver_names"))
        session_types = _int_key_map(_read_mapping(gateway, "session_types"))
        original_state = gateway.replay_state()
        if not original_state.has_replay:
            raise IRacingConnectionError(
                "No replay is loaded. Launch the selected .rpy in iRacing, remain out "
                "of the car, then retry."
            )

        gateway.pause()
        paused = _wait_until_paused(gateway, clock=clock, should_stop=should_stop)
        if should_stop():
            return result(STOP_CANCELLED)
        if not paused:
            state = gateway.replay_state()
            # Last-ditch pause: accept speed-0 as paused even when
            # IsReplayPlaying is stale, but never scan advancing playback.
            try:
                gateway.pause()
                clock.sleep(0.15)
                state = gateway.replay_state()
            except Exception:
                pass
            if state.is_playing:
                raise IRacingConnectionError(
                    "The replay is still playing. Pause it in iRacing before "
                    "scanning so fallback steps are not mistaken for markers."
                )

        gateway.seek_absolute_frame(0)
        at_start = _wait_for_frame(
            gateway, 0, timeout=COMMAND_TIMEOUT, tolerance=0,
            clock=clock, should_stop=should_stop,
        )
        if at_start is None:
            if should_stop():
                return result(STOP_CANCELLED)
            raise IRacingConnectionError(
                "Timed out while seeking to the beginning of the replay."
            )

        explicit = selected_session_nums is not None
        selected = (
            set() if selected_session_nums is None
            else {int(n) for n in selected_session_nums}
        )
        if explicit:
            considered.update(selected)
            if selected:
                _hop_to_session(
                    gateway, min(selected), clock=clock, should_stop=should_stop
                )
                at_start = gateway.replay_state()
        if should_stop():
            return result(STOP_CANCELLED)

        # DriverInfo/SessionInfo can be empty immediately after connecting;
        # the seek above gives them time to load, so retry before scanning.
        names_method = getattr(gateway, "driver_names", None)
        types_method = getattr(gateway, "session_types", None)
        info_deadline = clock.monotonic() + INFO_RETRY_SECONDS
        while clock.monotonic() < info_deadline and not should_stop():
            if not driver_names and callable(names_method):
                driver_names = _int_key_map(_read_mapping(gateway, "driver_names"))
            if not session_types and callable(types_method):
                session_types = _int_key_map(_read_mapping(gateway, "session_types"))
            if (driver_names or not callable(names_method)) and (
                session_types or not callable(types_method)
            ):
                break
            clock.sleep(0.1)

        options_method = getattr(gateway, "session_options", None)
        raw_options = []
        if callable(options_method):
            try:
                candidate_options = options_method()
                if isinstance(candidate_options, list):
                    raw_options = [opt for opt in candidate_options if isinstance(opt, dict)]
            except Exception:
                raw_options = []
        session_map = _session_map(session_types, raw_options)

        if explicit:
            if not selected:
                return result(STOP_END_OF_TAPE)
            ignored_sessions: set[int] = set()
        else:
            ignored_sessions = {
                num for num, name in session_map.items()
                if IRacingGateway.is_practice_or_qualifying_session(name)
            }
            considered.update(set(session_map) - ignored_sessions)

        last_frame = at_start.frame
        seen_frames: set[int] = set()
        pending: list[Incident] = []
        last_marker_frame = at_start.frame
        fallback_steps = 0
        fallback_step_frames = round(FALLBACK_STEP_SECONDS * 60)
        fallback_tolerance_frames = max(1, round(FALLBACK_STEP_TOLERANCE * 60))

        def emit_one(event: Incident) -> None:
            note_session(event)
            on_marker(event)

        def emit_pending() -> None:
            while pending:
                emit_one(pending.pop(0))

        for number in range(1, cap + 1):
            if should_stop():
                emit_pending()
                return result(STOP_CANCELLED)

            gateway.next_incident()
            state = _wait_for_next_frame(
                gateway, last_frame, timeout=NO_PROGRESS_TIMEOUT,
                clock=clock, should_stop=should_stop,
            )
            if state is None and not should_stop():
                # A stuck marker or flaky start-of-tape search can leave the
                # play head unchanged. Retry with small forward nudges.
                probe_frame = last_frame
                for _ in range(NUDGE_RETRIES):
                    if should_stop():
                        break
                    nudged_frame = _nudge_forward(
                        gateway, probe_frame, clock=clock, should_stop=should_stop
                    )
                    if nudged_frame is None:
                        break
                    probe_frame = nudged_frame
                    gateway.next_incident()
                    state = _wait_for_next_frame(
                        gateway, probe_frame, timeout=NO_PROGRESS_TIMEOUT,
                        clock=clock, should_stop=should_stop,
                    )
                    if state is not None and state.frame > last_frame:
                        break
            if should_stop():
                emit_pending()
                return result(STOP_CANCELLED)
            if state is None or state.frame <= last_frame:
                emit_pending()
                return result(STOP_END_OF_TAPE)

            last_frame = state.frame
            if state.frame in seen_frames:
                continue
            seen_frames.add(state.frame)
            if explicit:
                if state.session_num not in selected:
                    continue
            elif state.session_num in ignored_sessions:
                continue

            pending.append(_build_marker(state, original_state.tape_id, driver_names))

            # Measure from the scan start: session time resets at Session
            # boundaries and a frame delta keeps the fallback cadence stable.
            if abs(
                state.frame - last_marker_frame - fallback_step_frames
            ) <= fallback_tolerance_frames:
                fallback_steps += 1
            else:
                fallback_steps = 0
            last_marker_frame = state.frame

            if fallback_steps >= FALLBACK_STEP_RUN:
                # Retract the whole fallback run, keeping the genuine marker
                # before it, and stop before more playback steps cross the seam.
                del pending[-min(fallback_steps, len(pending)):]
                emit_pending()
                return result(STOP_FALLBACK_STOP)

            while len(pending) > PENDING_RUNWAY:
                emit_one(pending.pop(0))

        emit_pending()
        return result(STOP_LIMIT_REACHED if number >= cap else STOP_END_OF_TAPE)
    except Exception as exc:
        return result(STOP_ERROR, str(exc))
    finally:
        _restore_position(gateway, original_state, clock=clock, should_stop=should_stop)
        try:
            gateway.close()
        except Exception:
            pass


class ReplayMarkerScan(QThread):
    """GUI-facing seam for one deep Replay marker scan.

    Emits accepted Replay marker Events incrementally on ``marker_found`` and
    exactly one ``ReplayMarkerScanResult`` on ``completed``. Pending emission,
    nudge retries, Session hopping and tape restore are implementation details
    of :func:`scan_replay_markers`, not part of this surface.
    """

    marker_found = Signal(object)
    completed = Signal(object)

    def __init__(
        self,
        max_markers: int = MAX_MARKERS,
        selected_session_nums: set[int] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.max_markers = max(1, int(max_markers))
        self.selected_session_nums = (
            None if selected_session_nums is None
            else {int(n) for n in selected_session_nums}
        )
        self._stop = False

    def stop(self) -> None:
        """Request cancellation; markers already accepted are preserved."""

        self._stop = True

    def run(self) -> None:
        try:
            gateway = _gateway_factory()
            result = scan_replay_markers(
                gateway,
                on_marker=self.marker_found.emit,
                should_stop=lambda: self._stop,
                max_markers=self.max_markers,
                selected_session_nums=self.selected_session_nums,
            )
        except Exception as exc:
            result = ReplayMarkerScanResult(STOP_ERROR, (), str(exc))
        self.completed.emit(result)


__all__ = [
    "ReplayMarkerScan",
    "ReplayMarkerScanResult",
    "scan_replay_markers",
    "STOP_REASONS",
    "STOP_END_OF_TAPE",
    "STOP_FALLBACK_STOP",
    "STOP_LIMIT_REACHED",
    "STOP_CANCELLED",
    "STOP_ERROR",
]
