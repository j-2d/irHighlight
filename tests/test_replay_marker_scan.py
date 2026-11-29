"""Seam tests for the deep Replay marker scan.

Fakes enter through the module's internal ``_gateway_factory`` seam and its
internal clock; the GUI-facing ``ReplayMarkerScan`` never accepts a gateway
factory and never patches ``app.core.sdk_client.time``.
"""

import inspect
import unittest
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import patch

from app.core import replay_marker_scan as scan_module
from app.core.event_identity import PROVENANCE_REPLAY_MARKER, make_event_id
from app.core.models import ReplayState
from app.core.replay_marker_scan import (
    MARKER_KIND,
    STOP_CANCELLED,
    STOP_END_OF_TAPE,
    STOP_ERROR,
    STOP_FALLBACK_STOP,
    STOP_LIMIT_REACHED,
    STOP_REASONS,
    ReplayMarkerScan,
    ReplayMarkerScanResult,
    scan_replay_markers,
)
from app.core.sdk_client import IRacingConnectionError


class FakeClock:
    """Monotonic clock whose sleep advances time without blocking the test."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


class FakeGateway:
    """Gateway double exposing only the adapter methods the scan needs."""

    def __init__(self, incident_frames=(600, 1200, 1800), *, total_frames=60_000,
                 tape_id="tape-test", frame=0, playing=False,
                 session_by_frame=None, session_types=None, session_options=None,
                 names=None, camera_car_idx=-1, connect_error=None):
        self.incident_frames = sorted(incident_frames)
        self.total_frames = total_frames
        self.frame = frame
        self.original_frame = frame
        self.playing = playing
        self.original_playing = playing
        self.tape_id = tape_id
        self.session_by_frame = dict(session_by_frame or {})
        self._session_types = dict(session_types or {})
        self._session_options = [dict(opt) for opt in (session_options or [])]
        self.names = dict(names or {})
        self.camera_car_idx = camera_car_idx
        self.connect_error = connect_error
        self.searches = 0
        self.nudges = 0
        self.hops = 0
        self.seeks = []
        self.closed = False

    def connect(self):
        if self.connect_error is not None:
            raise self.connect_error

    @property
    def is_connected(self):
        return True

    def close(self):
        self.closed = True

    def replay_state(self):
        return ReplayState(
            frame=self.frame,
            frame_end=max(0, self.total_frames - self.frame),
            session_time=self.frame / 60.0,
            session_num=self.session_by_frame.get(self.frame, 0),
            is_playing=self.playing,
            camera_car_idx=self.camera_car_idx,
            tape_id=self.tape_id,
        )

    def replay_tape_id(self):
        return self.tape_id

    def driver_names(self):
        return dict(self.names)

    def session_types(self):
        return dict(self._session_types)

    def session_options(self):
        return [dict(opt) for opt in self._session_options]

    @staticmethod
    def is_practice_or_qualifying_session(session_type):
        text = (session_type or "").strip().casefold()
        return "practice" in text or "qualify" in text

    def pause(self):
        self.playing = False

    def play(self):
        self.playing = True

    def seek_absolute_frame(self, frame):
        self.seeks.append(int(frame))
        self.frame = max(0, min(self.total_frames, int(frame)))

    def seek_relative_frame(self, frames):
        self.nudges += 1
        self.seek_absolute_frame(self.frame + int(frames))

    def next_incident(self):
        self.searches += 1
        later = [frame for frame in self.incident_frames if frame > self.frame]
        if later:
            self.frame = later[0]
        elif self.incident_frames:
            self.frame = self.incident_frames[-1]

    def next_session(self):
        self.hops += 1


class FallbackGateway(FakeGateway):
    """One genuine marker, then iRacing's five-second fallback cadence."""

    def __init__(self, first_marker=11_413):
        super().__init__(incident_frames=[], total_frames=60_000)
        self.first_marker = first_marker

    def next_incident(self):
        self.searches += 1
        if self.searches == 1:
            self.frame = self.first_marker
        else:
            self.frame += 300


class StuckThenRecoverGateway(FakeGateway):
    """The first search is ignored until a one-frame nudge unsticks it."""

    def __init__(self):
        super().__init__(incident_frames=[300, 900])

    def next_incident(self):
        self.searches += 1
        if self.searches == 1:
            return
        later = [frame for frame in self.incident_frames if frame > self.frame]
        if later:
            self.frame = later[0]


class DelayedNudgeGateway(StuckThenRecoverGateway):
    """The nudge seek lands one poll late, as iRacing's broadcast can."""

    def __init__(self):
        super().__init__()
        self._pending_frame = None
        self._stale_polls = 0

    def seek_relative_frame(self, frames):
        self.nudges += 1
        self._pending_frame = self.frame + int(frames)
        self._stale_polls = 1

    def replay_state(self):
        if self._pending_frame is not None:
            if self._stale_polls > 0:
                self._stale_polls -= 1
                return super().replay_state()
            self.frame = self._pending_frame
            self._pending_frame = None
        return super().replay_state()


class SettlingStartGateway(FakeGateway):
    """The start seek settles asynchronously, briefly reporting frame 2."""

    def __init__(self):
        super().__init__(incident_frames=[2, 600])
        self._settle_polls = 0
        self.search_positions = []

    def seek_absolute_frame(self, frame):
        super().seek_absolute_frame(frame)
        if frame == 0:
            self.frame = 2
            self._settle_polls = 2

    def replay_state(self):
        if self._settle_polls > 0:
            self._settle_polls -= 1
            if self._settle_polls == 0:
                self.frame = 0
            return ReplayState(
                frame=2,
                frame_end=max(0, self.total_frames - 2),
                session_time=2 / 60.0,
                session_num=0,
                is_playing=self.playing,
                camera_car_idx=self.camera_car_idx,
                tape_id=self.tape_id,
            )
        return super().replay_state()

    def next_incident(self):
        self.search_positions.append(self.frame)
        super().next_incident()


class UnpausableGateway(FakeGateway):
    """iRacing ignores pause, so playback keeps advancing during a scan."""

    def __init__(self):
        super().__init__(incident_frames=[300, 900], playing=True)

    def pause(self):
        pass


class HoppingGateway(FakeGateway):
    """next_session lands on the first selected Session, before every marker."""

    def __init__(self):
        super().__init__(
            incident_frames=[600, 900, 1200],
            session_by_frame={0: 0, 300: 1, 600: 0, 900: 1, 1200: 2},
            session_types={0: "Practice", 1: "Race", 2: "Race"},
            session_options=[
                {"num": 0, "session_type": "Practice", "label": "Practice (S0)"},
                {"num": 1, "session_type": "Race", "label": "Heat (S1)"},
                {"num": 2, "session_type": "Race", "label": "Feature (S2)"},
            ],
        )

    def next_session(self):
        self.hops += 1
        self.frame = 300


class StoppingGateway(FakeGateway):
    """Requests cancellation from the scan after a chosen search."""

    def __init__(self, stop_after):
        super().__init__(incident_frames=[600, 1200, 1800, 2400, 3000, 3600, 4200, 4800])
        self.stop_after = stop_after
        self.scanner = None

    def next_incident(self):
        super().next_incident()
        if self.scanner is not None and self.searches == self.stop_after:
            self.scanner.stop()


def connect_signals(scanner):
    collected = SimpleNamespace(markers=[], completed=[], emitted_at_search=[])
    scanner.marker_found.connect(collected.markers.append)
    scanner.completed.connect(collected.completed.append)
    return collected


@contextmanager
def seam(gateway, clock=None):
    """Inject the fake adapter and clock through the module's internal seam."""

    with patch.object(scan_module, "_gateway_factory", lambda: gateway), \
         patch.object(scan_module, "_clock", clock if clock is not None else FakeClock()):
        yield


class ReplayMarkerSeamTests(unittest.TestCase):
    def test_gui_surface_has_no_gateway_factory_or_scan_detail_signals(self):
        params = inspect.signature(ReplayMarkerScan.__init__).parameters
        self.assertNotIn("gateway_factory", params)
        self.assertNotIn("clock", params)
        for name in (
            "status", "progress", "error", "scan_complete", "finished_scan",
            "incident_found",
        ):
            with self.subTest(signal=name):
                self.assertFalse(hasattr(ReplayMarkerScan, name))
        self.assertTrue(hasattr(ReplayMarkerScan, "marker_found"))
        self.assertTrue(hasattr(ReplayMarkerScan, "completed"))
        self.assertTrue(callable(ReplayMarkerScan.stop))
        self.assertTrue(callable(scan_module._gateway_factory))

    def test_completion_record_is_frozen_and_uses_a_canonical_reason(self):
        result = ReplayMarkerScanResult(STOP_END_OF_TAPE, (1, 2))
        self.assertIn(result.stop_reason, STOP_REASONS)
        self.assertEqual((1, 2), result.sessions_considered)
        self.assertEqual("", result.error)
        with self.assertRaises(FrozenInstanceError):
            result.stop_reason = STOP_ERROR

    def test_accepted_markers_are_emitted_incrementally(self):
        gateway = FakeGateway(
            [600, 1200, 1800, 2400, 3000, 3600, 4200, 4800]
        )
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)
        scanner.marker_found.connect(
            lambda event: signals.emitted_at_search.append(
                (event.frame, gateway.searches)
            )
        )
        signals.markers_at_completion = []
        scanner.completed.connect(
            lambda _result: signals.markers_at_completion.append(len(signals.markers))
        )

        with seam(gateway):
            scanner.run()

        self.assertEqual(1, len(signals.completed))
        self.assertEqual(
            [600, 1200, 1800, 2400, 3000, 3600, 4200, 4800],
            [event.frame for event in signals.markers],
        )
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)
        # Accepted markers cross the seam before the single completion record.
        self.assertLess(signals.emitted_at_search[0][1], gateway.searches)
        self.assertEqual([8], signals.markers_at_completion)
        self.assertTrue(gateway.closed)

    def test_fallback_steps_are_retracted_before_crossing_the_seam(self):
        # No genuine marker precedes the run: every step is fallback playback.
        gateway = FallbackGateway(first_marker=300)
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual([], signals.markers)
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_FALLBACK_STOP, signals.completed[0].stop_reason)
        # The scan stops as soon as the run is established instead of walking
        # hundreds of playback steps.
        self.assertLess(gateway.searches, 10)

    def test_fallback_stop_keeps_the_genuine_marker_before_the_run(self):
        gateway = FallbackGateway()
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual([11413], [event.frame for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_FALLBACK_STOP, signals.completed[0].stop_reason)

    def test_four_five_second_gaps_are_kept_when_a_later_marker_follows(self):
        gateway = FakeGateway([600, 900, 1200, 1500, 1800, 5000])
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual(
            [600, 900, 1200, 1500, 1800, 5000],
            [event.frame for event in signals.markers],
        )
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_nudge_recovery_stays_inside_the_implementation(self):
        gateway = StuckThenRecoverGateway()
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertGreaterEqual(gateway.nudges, 1)
        self.assertEqual([300, 900], [event.frame for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)
        self.assertEqual([], [name for name in ("status", "progress", "error")
                              if hasattr(scanner, name)])

    def test_nudge_that_lands_after_a_stale_poll_still_finds_later_markers(self):
        gateway = DelayedNudgeGateway()
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertGreaterEqual(gateway.nudges, 1)
        self.assertEqual([300, 900], [event.frame for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_settling_start_seek_keeps_an_early_marker(self):
        gateway = SettlingStartGateway()
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual([2, 600], [event.frame for event in signals.markers])
        self.assertEqual(0, gateway.search_positions[0])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_stalled_search_at_replay_start_is_retried(self):
        class StartStallGateway(FakeGateway):
            def __init__(self):
                super().__init__(incident_frames=[2400, 3000])
                self._stall_searches = 2

            def next_incident(self):
                if self.frame == 0 and self._stall_searches > 0:
                    self._stall_searches -= 1
                    self.searches += 1
                    return
                super().next_incident()

        gateway = StartStallGateway()
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual([2400, 3000], [event.frame for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_replay_that_ignores_pause_completes_with_an_error(self):
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(UnpausableGateway()):
            scanner.run()

        self.assertEqual([], signals.markers)
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_ERROR, signals.completed[0].stop_reason)
        self.assertIn("still playing", signals.completed[0].error.lower())

    def test_driver_names_are_retried_and_assigned_from_the_camera_car(self):
        class LateNamesGateway(FakeGateway):
            def __init__(self):
                super().__init__(incident_frames=[600], camera_car_idx=3)
                self.name_calls = 0

            def driver_names(self):
                self.name_calls += 1
                return {} if self.name_calls == 1 else {3: "Alice"}

        gateway = LateNamesGateway()
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertGreaterEqual(gateway.name_calls, 2)
        self.assertEqual([3], [event.car_idx for event in signals.markers])
        self.assertEqual(["Alice"], [event.driver_name for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_session_hopping_and_filtering_stay_inside_the_implementation(self):
        gateway = HoppingGateway()
        scanner = ReplayMarkerScan(selected_session_nums={1, 2})
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertGreaterEqual(gateway.hops, 1)
        # The unselected S0 marker ahead of the scan start must not cross the
        # seam; both selected Sessions produce markers.
        self.assertEqual([900, 1200], [event.frame for event in signals.markers])
        self.assertEqual([1, 2], [event.session_num for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual((1, 2), signals.completed[0].sessions_considered)
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_practice_and_qualifying_sessions_are_filtered(self):
        gateway = FakeGateway(
            [300, 600, 900],
            session_by_frame={300: 0, 600: 1, 900: 2},
            session_types={0: "Practice", 1: "Open Qualify", 2: "Race"},
        )
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual([900], [event.frame for event in signals.markers])
        self.assertEqual(1, len(signals.completed))
        self.assertEqual((2,), signals.completed[0].sessions_considered)

    def test_replay_tape_restore_stays_inside_the_implementation(self):
        gateway = FakeGateway(frame=900, playing=True)
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)

        with seam(gateway):
            scanner.run()

        self.assertEqual([600, 1200, 1800], [event.frame for event in signals.markers])
        self.assertEqual(900, gateway.frame)
        self.assertTrue(gateway.playing)
        self.assertIn(900, gateway.seeks)
        self.assertTrue(gateway.closed)

    def test_markers_carry_provenance_only_frame_session_kind_and_stable_ids(self):
        def scan(tape_id):
            gateway = FakeGateway(tape_id=tape_id)
            scanner = ReplayMarkerScan()
            signals = connect_signals(scanner)
            with seam(gateway):
                scanner.run()
            self.assertEqual(1, len(signals.completed))
            return signals.markers

        events = scan("tape-alpha")
        self.assertEqual([600, 1200, 1800], [event.frame for event in events])
        for event in events:
            self.assertEqual(PROVENANCE_REPLAY_MARKER, event.provenance)
            self.assertIsNone(event.severity)
            self.assertNotIn("severity", event.to_dict())
            self.assertEqual("iRacing replay marker", event.source)
            self.assertEqual(MARKER_KIND, event.kind)
            self.assertIn(event.session_num, (0,))
            self.assertEqual("tape-alpha", event.replay_tape_id)
            self.assertEqual(
                make_event_id("tape-alpha", event.frame, event.kind), event.event_id
            )

        self.assertEqual(
            [event.event_id for event in events],
            [event.event_id for event in scan("tape-alpha")],
        )
        self.assertNotEqual(
            [event.event_id for event in events],
            [event.event_id for event in scan("tape-beta")],
        )

    def test_stop_reason_end_of_tape(self):
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)
        with seam(FakeGateway()):
            scanner.run()
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_END_OF_TAPE, signals.completed[0].stop_reason)

    def test_stop_reason_fallback_stop(self):
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)
        with seam(FallbackGateway()):
            scanner.run()
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_FALLBACK_STOP, signals.completed[0].stop_reason)

    def test_stop_reason_limit_reached(self):
        scanner = ReplayMarkerScan(max_markers=2)
        signals = connect_signals(scanner)
        gateway = FakeGateway()
        with seam(gateway):
            scanner.run()
        self.assertEqual([600, 1200], [event.frame for event in signals.markers])
        self.assertEqual(STOP_LIMIT_REACHED, signals.completed[0].stop_reason)
        self.assertEqual(gateway.searches, 2)

    def test_stop_reason_cancelled_preserves_already_emitted_markers(self):
        gateway = StoppingGateway(stop_after=7)
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)
        gateway.scanner = scanner

        with seam(gateway):
            scanner.run()

        self.assertEqual(
            [600, 1200, 1800, 2400, 3000, 3600],
            [event.frame for event in signals.markers],
        )
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_CANCELLED, signals.completed[0].stop_reason)

    def test_stop_before_run_yields_cancelled_with_no_markers(self):
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)
        gateway = FakeGateway()
        scanner.stop()
        with seam(gateway):
            scanner.run()
        self.assertEqual([], signals.markers)
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_CANCELLED, signals.completed[0].stop_reason)

    def test_stop_reason_error_carries_detail(self):
        gateway = FakeGateway(
            connect_error=IRacingConnectionError("SDK unavailable")
        )
        scanner = ReplayMarkerScan()
        signals = connect_signals(scanner)
        with seam(gateway):
            scanner.run()
        self.assertEqual([], signals.markers)
        self.assertEqual(1, len(signals.completed))
        self.assertEqual(STOP_ERROR, signals.completed[0].stop_reason)
        self.assertIn("SDK unavailable", signals.completed[0].error)

    def test_internal_scan_function_takes_a_clock_not_a_module_patch(self):
        gateway = FakeGateway()
        markers = []
        result = scan_replay_markers(
            gateway,
            on_marker=markers.append,
            clock=FakeClock(),
        )
        self.assertEqual([600, 1200, 1800], [event.frame for event in markers])
        self.assertEqual(STOP_END_OF_TAPE, result.stop_reason)


if __name__ == "__main__":
    unittest.main()
