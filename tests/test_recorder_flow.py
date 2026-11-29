import json
import os
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.core import recorder as recorder_module
from app.core.models import Incident, ReplayState
from app.core.overlay_renderer import RenderResult, ass_escape
from app.core.recorder import NativeRecorder, NativeVideoWatcher, VIDEO_EXTENSIONS
from app.core.sdk_client import IRacingConnectionError, OfficialIncidentScanner
from app.core.standings import StandingsSampler


class FakeClock:
    """Monotonic clock whose sleep advances time without blocking the test."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


_real_wait_for_seek = recorder_module.wait_for_seek


def fast_wait_for_seek(gateway, target_frame, **kwargs):
    """Run the real seek helper with a short settle window for fast tests."""

    kwargs["settle_seconds"] = 0.05
    return _real_wait_for_seek(gateway, target_frame, **kwargs)


def connect_scanner(scanner):
    """Connect every scanner signal once and collect emissions for assertions."""

    collected = SimpleNamespace(
        incident_found=[], scan_complete=[], status=[], error=[]
    )
    scanner.incident_found.connect(collected.incident_found.append)
    scanner.scan_complete.connect(collected.scan_complete.append)
    scanner.status.connect(collected.status.append)
    scanner.error.connect(collected.error.append)
    return collected


class RecorderTestCase(unittest.TestCase):
    """Base for recorder tests: never discover FFmpeg from the host PATH.

    ``recorder.py`` imports ``find_ffmpeg`` into its own module namespace, so
    patching ``app.core.ffmpeg.find_ffmpeg`` (or ``shutil.which``) alone does
    not make these tests hermetic. Patch the imported name here; tests that
    exercise the no-FFmpeg fallback opt in explicitly via ``force_no_ffmpeg``.
    """

    def setUp(self):
        super().setUp()
        self._find_ffmpeg_patch = patch.object(
            recorder_module, "find_ffmpeg", return_value="ffmpeg"
        )
        self.find_ffmpeg = self._find_ffmpeg_patch.start()
        self.addCleanup(self._find_ffmpeg_patch.stop)

    def force_no_ffmpeg(self):
        """Make ``find_ffmpeg()`` report no FFmpeg for the current test."""
        self.find_ffmpeg.return_value = None


class FakeGateway:
    """Minimal stand-in for IRacingGateway used to exercise worker threads."""

    def __init__(self, total_frames: int = 6_000, incident_frames=None, video_dir: Path | None = None):
        self.total_frames = total_frames
        self.incident_frames = sorted(incident_frames or [600, 1_200, 1_800])
        self.video_dir = Path(video_dir) if video_dir else None
        self.frame = 0
        self.playing = False
        self.capture_active = False
        self.capture_started_at = 0
        self.calls: list[tuple] = []
        self._pending_capture: Path | None = None
        self.camera_car_idx = -1
        self.names: dict[int, str] = {}
        self.start_calls = 0

    def connect(self) -> None:
        self.calls.append(("connect",))

    def close(self) -> None:
        self.calls.append(("close",))

    @property
    def is_connected(self) -> bool:
        return True

    def replay_state(self) -> ReplayState:
        if self.playing:
            # Advance a full second of replay per poll so tests stay fast.
            self.frame = min(self.total_frames, self.frame + 60)
        return ReplayState(
            frame=self.frame,
            frame_end=max(0, self.total_frames - self.frame),
            session_time=self.frame / 60.0,
            session_num=0,
            is_playing=self.playing,
            camera_car_idx=self.camera_car_idx,
        )

    def driver_names(self) -> dict[int, str]:
        return dict(self.names)

    def pause(self) -> None:
        self.playing = False

    def play(self, speed: int = 1) -> None:
        self.playing = True

    def seek_absolute_frame(self, frame: int) -> None:
        self.frame = max(0, min(self.total_frames, int(frame)))

    def next_incident(self) -> None:
        later = [f for f in self.incident_frames if f > self.frame]
        if later:
            self.frame = later[0]
        else:
            # iRacing leaves the head in place at the final marker.
            self.frame = self.incident_frames[-1] if self.incident_frames else self.frame

    def set_auto_shot_camera(self, group: int = 1, camera: int = 0, car_idx=None) -> None:
        self.calls.append(("auto_shot", group, camera, car_idx))

    def set_car_camera(self, car_idx, group, camera) -> None:
        self.calls.append(("car_camera", car_idx, group, camera))

    def set_auto_shot(self, enabled: bool) -> None:
        self.calls.append(("set_auto_shot", enabled))

    def set_incident_auto_camera(self, group: int = 1, camera: int = 0) -> None:
        self.calls.append(("auto_camera", group, camera))

    def set_incident_camera(self, group: int = 1, camera: int = 0) -> None:
        self.calls.append(("camera", group, camera))

    def set_ui_hidden(self, hidden: bool) -> None:
        self.calls.append(("ui_hidden", hidden))

    def start_video_capture(self) -> None:
        self.start_calls += 1
        self.capture_active = True
        self.capture_started_at = self.frame
        if self.video_dir is not None:
            self.video_dir.mkdir(parents=True, exist_ok=True)
            self._pending_capture = self.video_dir / f"capture_{self.capture_started_at}.mp4"

    def end_video_capture(self) -> None:
        self.capture_active = False
        if self._pending_capture is not None:
            self._pending_capture.write_bytes(b"native video bytes")
            self._pending_capture = None


class ImmediateWatcher:
    """Replace the polling watcher so tests do not sleep waiting for files."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def snapshot(self):
        return {}

    def wait_for_new_file(
        self, before, *, timeout=90.0, stable_for=1.5, stop_requested=None,
        capture_started_at=None, cancel_grace=10.0,
    ):
        candidates = sorted(self.directory.glob("*.mp4"))
        return candidates[-1] if candidates else None


class SettlingStartGateway(FakeGateway):
    """Seek to frame 0 settles asynchronously, briefly reporting frame 2."""

    def __init__(self):
        super().__init__(incident_frames=[0, 2, 600])
        self._settle_polls = 0
        self.search_positions: list[int] = []

    def seek_absolute_frame(self, frame: int) -> None:
        super().seek_absolute_frame(frame)
        if frame == 0:
            self.frame = 2
            self._settle_polls = 2

    def replay_state(self) -> ReplayState:
        if self._settle_polls > 0:
            self._settle_polls -= 1
            if self._settle_polls == 0:
                self.frame = 0
            return ReplayState(
                frame=2, frame_end=self.total_frames - 2,
                session_time=2 / 60.0, session_num=0, is_playing=False,
            )
        return super().replay_state()

    def next_incident(self) -> None:
        self.search_positions.append(self.frame)
        super().next_incident()


class DisabledCaptureGateway(FakeGateway):
    """A gateway that reports native video capture as disabled in iRacing."""

    def __init__(self):
        super().__init__()
        self.enabled_checked = 0

    def vidcap_enabled(self) -> bool:
        self.enabled_checked += 1
        return False


class NoCaptureGateway(FakeGateway):
    """iRacing accepts the toggle but never starts writing a native clip."""

    def __init__(self):
        super().__init__()
        self.active_checked = 0

    def vidcap_active(self) -> bool:
        self.active_checked += 1
        return False


class AutoCameraFailureGateway(FakeGateway):
    """Auto-shot is unsupported, but the incident camera still works."""

    def __init__(self, video_dir: Path):
        super().__init__(video_dir=video_dir)
        self.auto_camera_calls = 0

    def set_car_camera(self, car_idx, group, camera) -> None:
        self.auto_camera_calls += 1
        raise IRacingConnectionError("auto-shot unsupported")


class StuckMarkerGateway(FakeGateway):
    """The first search repeats the current frame; a nudge frees it."""

    def __init__(self):
        super().__init__(incident_frames=[300, 900])
        self.searches = 0
        self.nudges = 0

    def seek_relative_frame(self, frames: int) -> None:
        self.nudges += 1
        self.frame += frames

    def next_incident(self) -> None:
        self.searches += 1
        if self.searches == 1:
            # Same-frame/duplicate marker: the play head does not move.
            self.frame = 0
            return
        super().next_incident()


class AsyncNudgeGateway(StuckMarkerGateway):
    """The nudge seek lands one poll late, as iRacing's broadcast can."""

    def __init__(self):
        super().__init__()
        self._pending_frame = None
        self._stale_polls = 0

    def seek_relative_frame(self, frames: int) -> None:
        self.nudges += 1
        self._pending_frame = self.frame + frames
        self._stale_polls = 1

    def replay_state(self) -> ReplayState:
        if self._pending_frame is not None:
            if self._stale_polls > 0:
                self._stale_polls -= 1
                return ReplayState(
                    frame=self.frame,
                    frame_end=max(0, self.total_frames - self.frame),
                    session_time=self.frame / 60.0,
                    session_num=0,
                    is_playing=False,
                )
            self.frame = self._pending_frame
            self._pending_frame = None
        return super().replay_state()


class DelayedDriverInfoGateway(FakeGateway):
    """DriverInfo is empty on the first read and available after the seek."""

    def __init__(self):
        super().__init__(incident_frames=[600])
        self.camera_car_idx = 3
        self.name_calls = 0

    def driver_names(self) -> dict[int, str]:
        self.name_calls += 1
        return {} if self.name_calls == 1 else {3: "Alice"}


class UnpausableGateway(FakeGateway):
    """iRacing ignored the pause command, so normal playback keeps advancing."""

    def __init__(self):
        super().__init__(incident_frames=[300, 900])
        self.playing = True

    def pause(self) -> None:
        pass


class NeverSeekingGateway(FakeGateway):
    """A dropped seek broadcast: the play head never reaches the target."""

    def __init__(self, video_dir: Path | None = None):
        super().__init__(incident_frames=[600], video_dir=video_dir)
        self.seek_attempts: list[int] = []

    def seek_absolute_frame(self, frame: int) -> None:
        if frame:
            # The final restore seek targets frame 0 and is not a retry.
            self.seek_attempts.append(frame)
        # Deliberately leave self.frame unchanged.


class NearbySeekGateway(FakeGateway):
    """A seek clamped 20 frames late, as at a session boundary or tape end."""

    def __init__(self, video_dir: Path | None = None):
        super().__init__(incident_frames=[600], video_dir=video_dir)
        self.seek_attempts: list[int] = []

    def seek_absolute_frame(self, frame: int) -> None:
        if frame:
            self.seek_attempts.append(frame)
            frame += 20
        super().seek_absolute_frame(frame)


class IgnoredPauseGateway(FakeGateway):
    """The first pause broadcast is ignored during recording."""

    def __init__(self):
        super().__init__(incident_frames=[600])
        self.playing = True
        self.pause_calls = 0
        self.seek_attempts: list[int] = []

    def pause(self) -> None:
        self.pause_calls += 1
        # Only the worker's verification pause is ignored; cleanup can pause.
        if self.pause_calls > 1:
            self.playing = False

    def seek_absolute_frame(self, frame: int) -> None:
        if frame == 600:
            self.seek_attempts.append(frame)
        super().seek_absolute_frame(frame)


class FallbackStepGateway(FakeGateway):
    """Reproduces iRacing advancing 5 s per search when no marker remains.

    The real manifest from 2026-11-27 held one marker at frame 11,413 followed
    by 691 steps of exactly 300 frames, which is this fallback, not incidents.
    """

    def __init__(self, first_marker: int = 11_413, step: int = 300):
        super().__init__(total_frames=60_000, incident_frames=[])
        self.first_marker = first_marker
        self.step = step
        self.searches = 0

    def next_incident(self) -> None:
        self.searches += 1
        if self.searches == 1:
            self.frame = self.first_marker
        else:
            self.frame = min(self.total_frames, self.frame + self.step)


class SparseGapGateway(FakeGateway):
    """Genuine markers may occasionally sit five seconds apart."""

    def __init__(self, incident_frames):
        super().__init__(incident_frames=incident_frames)


class OfficialIncidentScannerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        time_patch = patch("app.core.sdk_client.time", self.clock)
        time_patch.start()
        self.addCleanup(time_patch.stop)

    def test_no_progress_timeout_is_clamped_to_at_least_one_second(self):
        for requested in (0.2, 0.0, -5.0):
            with self.subTest(requested=requested):
                scanner = OfficialIncidentScanner(
                    gateway_factory=lambda: None, no_progress_timeout=requested
                )
                self.assertGreaterEqual(scanner.no_progress_timeout, 1.0)
                self.assertEqual(1.0, scanner.no_progress_timeout)

    def test_scanner_starts_at_exact_frame_zero_and_keeps_early_marker(self):
        gateway = SettlingStartGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        # A tolerance-based wait would have started at frame 2 and skipped it.
        self.assertEqual([2, 600], [event.frame for event in signals.incident_found])
        self.assertEqual(0, gateway.search_positions[0])

    def test_scanner_nudges_past_repeated_marker_and_continues(self):
        gateway = StuckMarkerGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        # The stuck search was retried after a nudge instead of aborting.
        self.assertGreaterEqual(gateway.nudges, 1)
        self.assertEqual([300, 900], [event.frame for event in signals.incident_found])

    def test_scanner_survives_a_nudge_that_lands_after_the_first_poll(self):
        gateway = AsyncNudgeGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        # A tolerance-based nudge wait accepted the stale frame and abandoned
        # the scan before these later markers.
        self.assertGreaterEqual(gateway.nudges, 1)
        self.assertEqual([300, 900], [event.frame for event in signals.incident_found])

    def test_five_second_fallback_steps_are_not_reported_as_incidents(self):
        gateway = FallbackStepGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([11_413], [event.frame for event in signals.incident_found])
        result = signals.scan_complete[0]
        events = result[0] if isinstance(result, tuple) else result
        self.assertEqual([11_413], [event.frame for event in events])
        # The scan stopped as soon as the 5 s cadence was established instead
        # of walking the whole replay and fabricating hundreds of markers.
        self.assertLess(gateway.searches, 20)
        self.assertTrue(any("five seconds" in line for line in signals.status))

    def test_replay_without_markers_reports_none_instead_of_the_first_step(self):
        gateway = FallbackStepGateway(first_marker=300)
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([], signals.incident_found)
        self.assertTrue(any("Found 0 replay incident" in line for line in signals.status))

    def test_four_five_second_gaps_are_kept_when_a_later_marker_follows(self):
        gateway = SparseGapGateway([600, 900, 1_200, 1_500, 1_800, 5_000])
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual(
            [600, 900, 1_200, 1_500, 1_800, 5_000],
            [event.frame for event in signals.incident_found],
        )

    def test_scanner_refuses_to_scan_while_the_replay_is_still_playing(self):
        gateway = UnpausableGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.incident_found)
        self.assertEqual(1, len(signals.error))
        self.assertIn("still playing", signals.error[0].lower())

    def test_scanner_retries_driver_info_after_the_start_settles(self):
        gateway = DelayedDriverInfoGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertGreaterEqual(gateway.name_calls, 2)
        self.assertEqual(["Alice"], [event.driver_name for event in signals.incident_found])

    def test_scanner_assigns_driver_from_camera_car_idx(self):
        gateway = FakeGateway(incident_frames=[600])
        gateway.camera_car_idx = 3
        gateway.names = {3: "Alice"}
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([3], [event.car_idx for event in signals.incident_found])
        self.assertEqual(["Alice"], [event.driver_name for event in signals.incident_found])

    def test_scanner_ignores_practice_and_qualifying_sessions(self):
        class SessionTypeGateway(FakeGateway):
            def __init__(self):
                super().__init__(incident_frames=[300, 600, 900])
                self.session_by_frame = {300: 0, 600: 1, 900: 2}

            def replay_state(self) -> ReplayState:
                state = super().replay_state()
                return ReplayState(
                    frame=state.frame,
                    frame_end=state.frame_end,
                    session_time=state.session_time,
                    session_num=self.session_by_frame.get(state.frame, 0),
                    is_playing=state.is_playing,
                    camera_car_idx=state.camera_car_idx,
                )

            def session_types(self):
                return {0: "Practice", 1: "Lone Qualify", 2: "Race"}

        gateway = SessionTypeGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([900], [e.frame for e in signals.incident_found])
        self.assertEqual([2], [e.session_num for e in signals.incident_found])
        self.assertTrue(any("Ignoring practice/qualifying" in s for s in signals.status))

    def test_scanner_respects_selected_session_nums(self):
        class SessionTypeGateway(FakeGateway):
            def __init__(self):
                super().__init__(incident_frames=[300, 600, 900, 1200])
                self.session_by_frame = {300: 0, 600: 1, 900: 2, 1200: 4}

            def replay_state(self) -> ReplayState:
                state = super().replay_state()
                return ReplayState(
                    frame=state.frame,
                    frame_end=state.frame_end,
                    session_time=state.session_time,
                    session_num=self.session_by_frame.get(state.frame, 0),
                    is_playing=state.is_playing,
                    camera_car_idx=state.camera_car_idx,
                )

            def session_types(self):
                return {0: "Practice", 1: "Open Qualify", 2: "Race", 4: "Race"}

            def session_options(self):
                return [
                    {"num": 0, "session_type": "Practice", "session_name": "PRACTICE", "label": "Practice (S0)"},
                    {"num": 1, "session_type": "Open Qualify", "session_name": "QUALIFY", "label": "Open Qualify (S1)"},
                    {"num": 2, "session_type": "Race", "session_name": "HEAT 1", "label": "Heat 1 (S2)"},
                    {"num": 4, "session_type": "Race", "session_name": "FEATURE", "label": "Feature (S4)"},
                ]

        gateway = SessionTypeGateway()
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway,
            no_progress_timeout=0.2,
            selected_session_nums={2, 4},
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([900, 1200], [e.frame for e in signals.incident_found])
        self.assertTrue(any("Scanning sessions" in s for s in signals.status))
        self.assertFalse(any("Ignoring practice/qualifying" in s for s in signals.status))

    def test_scanner_retries_when_search_stalls_at_replay_start(self):
        class StartStallGateway(FakeGateway):
            def __init__(self):
                super().__init__(total_frames=6_000, incident_frames=[2_400, 3_000])
                self.frame = 0
                self._stall_searches = 2

            def next_incident(self) -> None:
                if self.frame == 0 and self._stall_searches > 0:
                    self._stall_searches -= 1
                    # Simulate iRacing leaving play head at 0 on early search.
                    self.frame = 0
                    return
                super().next_incident()

        gateway = StartStallGateway()
        scanner = OfficialIncidentScanner(gateway_factory=lambda: gateway, no_progress_timeout=0.2)
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([2400, 3000], [e.frame for e in signals.incident_found])
        self.assertTrue(any("Found 2 replay incident marker(s)." in s for s in signals.status))

    def test_scanner_finds_every_marker_and_restores_position(self):
        gateway = FakeGateway()
        gateway.frame = 900  # original position to restore
        scanner = OfficialIncidentScanner(
            gateway_factory=lambda: gateway, no_progress_timeout=0.2
        )
        signals = connect_scanner(scanner)

        scanner.run()

        self.assertEqual([], signals.error)
        self.assertEqual([600, 1_200, 1_800], [event.frame for event in signals.incident_found])
        self.assertEqual(3, len(signals.incident_found))
        self.assertTrue(all(
            event.source == "iRacing replay marker" for event in signals.incident_found
        ))
        self.assertEqual(900, gateway.frame)

    def test_markers_carry_provenance_only_and_keep_ids_across_rescans(self):
        class TapeGateway(FakeGateway):
            def __init__(self, tape_id):
                super().__init__()
                self.tape_id = tape_id

            def replay_state(self) -> ReplayState:
                return replace(super().replay_state(), tape_id=self.tape_id)

        def scan(tape_id):
            gateway = TapeGateway(tape_id)
            scanner = OfficialIncidentScanner(
                gateway_factory=lambda: gateway, no_progress_timeout=0.2
            )
            signals = connect_scanner(scanner)
            scanner.run()
            self.assertEqual([], signals.error)
            return signals.incident_found

        events = scan("tape-alpha")
        self.assertEqual([600, 1_200, 1_800], [event.frame for event in events])
        for event in events:
            self.assertEqual("Replay marker", event.provenance)
            self.assertIsNone(event.severity)
            self.assertNotIn("severity", event.to_dict())
            self.assertEqual("tape-alpha", event.replay_tape_id)

        same_tape = scan("tape-alpha")
        other_tape = scan("tape-beta")
        self.assertEqual([e.event_id for e in events], [e.event_id for e in same_tape])
        self.assertNotEqual([e.event_id for e in events], [e.event_id for e in other_tape])


class NativeRecorderTests(RecorderTestCase):
    def setUp(self):
        super().setUp()
        self._original_watcher = recorder_module.NativeVideoWatcher
        recorder_module.NativeVideoWatcher = ImmediateWatcher

    def tearDown(self):
        recorder_module.NativeVideoWatcher = self._original_watcher
        super().tearDown()

    def test_no_ffmpeg_preserves_native_clips_and_claims_no_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            output_dir = root / "output"
            gateway = FakeGateway(video_dir=video_dir)
            incidents = [
                Incident(time=10.0, kind="Replay incident marker", severity="Official",
                         description="one", frame=600),
                Incident(time=20.0, kind="Replay incident marker", severity="Official",
                         description="two", frame=1_200, include=False),
                Incident(time=30.0, kind="Replay incident marker", severity="Official",
                         description="three", frame=1_800),
            ]
            recorder = NativeRecorder(
                incidents,
                pre_roll=1.0,
                post_roll=1.0,
                output_dir=str(output_dir),
                video_dir=str(video_dir),
                settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            errors = []
            done = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)

            self.force_no_ffmpeg()
            recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("FFmpeg was not found", errors[0])
            self.assertEqual([], done)
            # Only the two included events are captured, and both Native clips
            # survive even though no Combined video could be produced.
            self.assertEqual(2, len(recorder._clips))
            self.assertTrue(all(path.is_file() for path in recorder._clips))
            self.assertEqual("Recorded", incidents[0].recording_status)
            self.assertEqual("Pending", incidents[1].recording_status)
            self.assertEqual("Recorded", incidents[2].recording_status)
            manifest_path = output_dir / "highlight_manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(4, manifest["schema_version"])
            self.assertEqual("native_only", manifest["output_mode"])
            self.assertEqual("failed", manifest["run_status"])
            self.assertEqual("success", manifest["stages"]["native_clips"])
            self.assertEqual("failed", manifest["stages"]["combined_video"])
            self.assertEqual("skipped", manifest["stages"]["presentation"])
            self.assertIsNone(manifest["combined_output"])
            self.assertIsNone(manifest["final_output"])
            self.assertEqual(False, manifest["cancelled"])
            self.assertEqual(1.0, manifest["pre_roll_seconds"])
            self.assertEqual(1.0, manifest["post_roll_seconds"])
            self.assertEqual(str(video_dir), manifest["native_video_dir"])
            self.assertIsNone(manifest["fallback_video_dir"])
            self.assertEqual([str(path) for path in recorder._clips], manifest["clips"])
            self.assertEqual([event.to_dict() for event in incidents], manifest["events"])
            self.assertIn("created_at", manifest)
            # Capture must be stopped and playback paused at the end.
            self.assertFalse(gateway.capture_active)
            self.assertFalse(gateway.playing)

    def test_native_only_success_writes_strict_contract_and_keeps_native_clips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            output = root / "output"
            gateway = FakeGateway(video_dir=video_dir)
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0, str(output),
                video_dir=str(video_dir), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            errors = []
            done = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)
            recorder.status.connect(statuses.append)

            recorder.run()

            combined = output / f"highlights_{recorder._run_timestamp}.mp4"
            self.assertEqual([], errors)
            self.assertEqual([str(combined)], done)
            self.assertTrue(combined.is_file())
            self.assertTrue(any("Native-only (diagnostic)" in line for line in statuses))
            self.assertTrue(any("Combined video" in line for line in statuses))
            self.assertEqual(2, len(recorder._clips))
            self.assertTrue(all(path.is_file() for path in recorder._clips))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(4, manifest["schema_version"])
            self.assertEqual("native_only", manifest["output_mode"])
            self.assertEqual("success", manifest["run_status"])
            self.assertEqual({
                "native_clips": "success",
                "combined_video": "success",
                "presentation": "skipped",
            }, manifest["stages"])
            self.assertEqual(str(combined), manifest["combined_output"])
            self.assertIsNone(manifest["final_output"])
            self.assertEqual([str(path) for path in recorder._clips], manifest["clips"])

    def test_selected_events_are_recorded_in_replay_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            output = root / "output"
            gateway = FakeGateway(video_dir=video_dir)
            # Supplied in discovery order, not replay order.
            discovered = [make_incident(1_800), make_incident(600), make_incident(1_200)]
            recorder = NativeRecorder(
                discovered, 0.0, 0.0, str(output), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            emitted = []
            statuses = []
            recorder.event_done.connect(
                lambda event: emitted.append((event.frame, event.output_path))
            )
            recorder.status.connect(statuses.append)

            recorder.run()

            self.assertEqual([600, 1_200, 1_800], [frame for frame, _path in emitted])
            for index, (_frame, path) in enumerate(emitted, 1):
                destination = Path(path)
                self.assertTrue(destination.name.startswith(f"clip_{index:03d}_"))
                self.assertTrue(destination.is_file())
            self.assertIn(
                "Recording selected Events in replay order: frame 600, 1,200, 1,800.",
                statuses,
            )
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [f"clip_{index:03d}_" for index in range(1, 4)],
                [Path(path).name[:9] for path in manifest["clips"]],
            )
            self.assertEqual("success", manifest["run_status"])

    def test_status_log_reports_skipped_events_and_native_only_presentation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            output = root / "output"
            excluded = make_incident(1_200)
            excluded.include = False
            incidents = [make_incident(600), excluded, make_incident(1_800)]
            recorder = NativeRecorder(
                incidents, 0.0, 0.0, str(output), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: FakeGateway(video_dir=video_dir),
            )
            statuses = []
            errors = []
            recorder.status.connect(statuses.append)
            recorder.error.connect(errors.append)
            self.force_no_ffmpeg()

            recorder.run()

            self.assertIn(
                "Skipped Event (Include off): frame 1200, Replay incident marker.",
                statuses,
            )
            self.assertEqual("Pending", excluded.recording_status)
            self.assertTrue(any("B-roll skipped" in line for line in statuses))
            self.assertTrue(any("plain title sequence" in line for line in statuses))
            self.assertIn(
                "Overlay stage skipped: Native-only (diagnostic) mode produces no Final video.",
                statuses,
            )
            # A failed promised stage is a logged error, never a silent skip.
            self.assertTrue(any("FFmpeg was not found" in line for line in statuses))
            self.assertEqual(1, len(errors))
            self.assertEqual("Recorded", incidents[0].recording_status)
            self.assertEqual("Recorded", incidents[2].recording_status)
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertIsNone(manifest["final_output"])

    def test_one_event_fails_while_another_is_recorded_in_a_failed_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            output = root / "output"
            first = make_incident(600)
            second = make_incident(1_200)
            gateway = SecondEventFailureGateway(video_dir)
            recorder = NativeRecorder(
                [first, second], 0.0, 0.0, str(output), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            emitted = []
            errors = []
            done = []
            recorder.event_done.connect(lambda event: emitted.append(event.frame))
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)

            recorder.run()

            self.assertEqual([600, 1_200], emitted)
            self.assertEqual("Recorded", first.recording_status)
            self.assertEqual("Failed", second.recording_status)
            self.assertEqual([1_200], gateway.failed_frames)
            self.assertEqual(1, len(errors))
            self.assertEqual([], done)
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertIsNone(manifest["final_output"])
            self.assertFalse((output / "highlights.mp4").exists())
            self.assertTrue(Path(first.output_path).is_file())

    def test_records_from_fallback_when_saved_video_folder_is_the_old_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "Documents" / "iRacing" / "videos"
            current = root / "OneDrive" / "Documents" / "iRacing" / "videos"
            legacy.mkdir(parents=True)
            current.mkdir(parents=True)
            # iRacing writes to the current OneDrive folder while the stale
            # setting still names the old non-OneDrive folder.
            gateway = FakeGateway(video_dir=current)
            incident = Incident(
                time=10.0, kind="Replay incident marker", severity="Official",
                description="marker", frame=600,
            )
            with patch.object(recorder_module, "default_video_dir", return_value=current), \
                    patch.object(recorder_module, "legacy_video_dir", return_value=legacy):
                recorder = NativeRecorder(
                    [incident], pre_roll=0.0, post_roll=0.0,
                    output_dir=str(root / "output"), video_dir=str(legacy),
                    settle_seconds=0.0, gateway_factory=lambda: gateway,
                )
                statuses = []
                errors = []
                recorder.status.connect(statuses.append)
                recorder.error.connect(errors.append)

                recorder.run()

            self.assertEqual([], errors)
            self.assertEqual("Recorded", incident.recording_status)
            self.assertIsNotNone(incident.output_path)
            self.assertTrue(Path(incident.output_path).is_file())
            self.assertTrue(any("fallback folder" in line for line in statuses))

    def test_fallback_activates_when_onedrive_videos_child_is_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "Documents" / "iRacing" / "videos"
            current = root / "OneDrive" / "Documents" / "iRacing" / "videos"
            legacy.mkdir(parents=True)
            current.parent.mkdir(parents=True, exist_ok=True)  # OneDrive Documents/iRacing exists, videos/ does not
            with patch.object(recorder_module, "default_video_dir", return_value=current), \
                    patch.object(recorder_module, "legacy_video_dir", return_value=legacy):
                recorder = NativeRecorder(
                    [], pre_roll=0.0, post_roll=0.0,
                    output_dir=str(root / "output"), video_dir=str(legacy),
                    settle_seconds=0.0, gateway_factory=lambda: None,
                )
            self.assertEqual(current, recorder.fallback_video_dir)

    def test_stop_during_recording_combines_completed_clips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = FakeGateway(video_dir=video_dir)
            incidents = [
                Incident(time=10.0, kind="Replay incident marker", severity="Official",
                         description="one", frame=600),
                Incident(time=20.0, kind="Replay incident marker", severity="Official",
                         description="two", frame=1_200),
                Incident(time=30.0, kind="Replay incident marker", severity="Official",
                         description="excluded", frame=1_800, include=False),
            ]
            recorder = NativeRecorder(
                incidents, pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            cancelled = []
            statuses = []
            emitted = []
            recorder.cancelled.connect(cancelled.append)
            recorder.status.connect(statuses.append)
            recorder.event_done.connect(lambda event: emitted.append(
                (event.frame, event.recording_status)
            ))

            original_record = recorder._record_one

            def record_and_stop(*args, **kwargs):
                clip = original_record(*args, **kwargs)
                recorder._stop = True
                return clip

            combined = root / "output" / "highlights_20261127_120000.mp4"
            combined.parent.mkdir(parents=True, exist_ok=True)
            combined.write_bytes(b"combined")

            recorder._record_one = record_and_stop
            recorder._combine_clips = lambda force=False: combined if force and recorder._clips else None
            done = []
            errors = []
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)
            recorder.run()

            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))

        self.assertTrue(recorder.was_cancelled)
        self.assertEqual([str(combined)], cancelled)
        self.assertEqual([], done)
        self.assertEqual([], errors)
        self.assertTrue(any("Combined video created" in s for s in statuses))
        self.assertFalse(any("Highlight output created" in s for s in statuses))
        self.assertEqual("stopped", manifest["run_status"])
        self.assertIsNone(manifest["final_output"])
        # The unrecorded selected Event is Stopped; excluded Events are not.
        self.assertEqual("Recorded", incidents[0].recording_status)
        self.assertEqual("Stopped", incidents[1].recording_status)
        self.assertEqual("Pending", incidents[2].recording_status)
        self.assertEqual([(600, "Recorded"), (1_200, "Stopped")], emitted)

    def test_close_failure_is_logged_and_late_stop_does_not_report_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            class CloseFailureGateway(FakeGateway):
                def close(self):
                    raise IRacingConnectionError("close rejected")

            gateway = CloseFailureGateway(video_dir=root / "videos")
            recorder = NativeRecorder(
                [make_incident(600)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            original_combine = recorder._combine_clips

            def combine_then_stop(*args, **kwargs):
                result = original_combine(*args, **kwargs)
                recorder._stop = True
                return result

            recorder._combine_clips = combine_then_stop
            statuses = []
            done = []
            cancelled = []
            recorder.status.connect(statuses.append)
            recorder.done.connect(done.append)
            recorder.cancelled.connect(cancelled.append)

            recorder.run()

            self.assertIn(
                "Could not close the iRacing connection after the run: close rejected",
                statuses,
            )
            self.assertEqual([], done)
            self.assertEqual(1, len(cancelled))
            manifest_path = root / "output" / "highlight_manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual("stopped", manifest["run_status"])

    def test_recording_starts_before_incident_and_ends_after_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = FakeGateway(video_dir=video_dir)
            incident = Incident(time=20.0, kind="Replay incident marker", severity="Official",
                                description="event", frame=1_200)
            recorder = NativeRecorder(
                [incident], pre_roll=2.0, post_roll=2.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )

            recorder.run()

            # 2 s pre-roll at 60 fps means capture starts near frame 1080.
            self.assertEqual(1_080, gateway.capture_started_at)
            self.assertIsNotNone(incident.output_path)

    def test_disabled_native_capture_fails_before_starting_capture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = DisabledCaptureGateway()
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            recorder.error.connect(errors.append)

            recorder.run()

            self.assertEqual(1, gateway.enabled_checked)
            self.assertEqual(0, gateway.start_calls)
            self.assertEqual(1, len(errors))
            self.assertIn("disabled", errors[0].lower())
            self.assertIn("video settings", errors[0].lower())
            self.assertEqual("Failed", incident.recording_status)

    def test_vidcap_active_false_reports_error_without_a_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = NoCaptureGateway()
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            done = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)
            clock = FakeClock()
            time_stub = SimpleNamespace(
                monotonic=clock.monotonic, sleep=clock.sleep,
                time=time.time, strftime=time.strftime,
            )

            with patch.object(recorder_module, "time", time_stub):
                recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("did not start native video capture", errors[0].lower())
            self.assertEqual([], done)
            self.assertEqual(0, len(recorder._clips))
            self.assertEqual("Failed", incident.recording_status)
            self.assertIsNone(incident.output_path)
            self.assertFalse(gateway.capture_active)
            self.assertGreaterEqual(gateway.active_checked, 2)
            self.assertEqual([], list(video_dir.glob("*")))

    def test_failed_auto_camera_falls_back_to_the_configured_incident_camera(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = AutoCameraFailureGateway(video_dir)
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.status.connect(statuses.append)

            recorder.run()

            self.assertEqual([], errors)
            self.assertGreaterEqual(gateway.auto_camera_calls, 1)
            self.assertIn(("camera", 1, 0), gateway.calls)
            self.assertTrue(any("car camera unavailable" in line.lower() for line in statuses))
            self.assertEqual("Recorded", incident.recording_status)
            self.assertTrue(Path(incident.output_path).is_file())

    def test_event_without_a_frame_uses_the_legacy_approximate_frame(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = FakeGateway(video_dir=video_dir)
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="legacy marker", frame=None)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            statuses = []
            errors = []
            recorder.status.connect(statuses.append)
            recorder.error.connect(errors.append)

            recorder.run()

            self.assertEqual([], errors)
            self.assertTrue(any("approximate frame" in line for line in statuses))
            self.assertEqual(600, gateway.capture_started_at)
            self.assertEqual("Recorded", incident.recording_status)
            self.assertTrue(Path(incident.output_path).is_file())

    def test_no_selected_incidents_is_reported_without_recording(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="skipped", frame=600, include=False)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: None,
            )
            errors = []
            done = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)

            recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("no incidents are selected", errors[0].lower())
            self.assertEqual([], done)
            self.assertEqual([], recorder._clips)
            self.assertEqual("Pending", incident.recording_status)
            self.assertEqual([], list((root / "output").glob("*.mp4")))
            self.assertTrue((root / "output" / "highlight_manifest.json").is_file())

    def test_no_replay_loaded_is_reported_without_recording(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = FakeGateway(total_frames=0, incident_frames=[])
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            recorder.error.connect(errors.append)

            recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("no replay is loaded", errors[0].lower())
            self.assertIn(("close",), gateway.calls)
            self.assertEqual([], recorder._clips)
            self.assertEqual("Pending", incident.recording_status)
            self.assertEqual([], list((root / "videos").glob("*")))

    def test_missing_native_file_marks_the_event_without_a_clip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = FakeGateway()  # no video_dir: iRacing writes no clip
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            done = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)
            recorder.status.connect(statuses.append)

            recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("not every selected event", errors[0].lower())
            self.assertEqual([], done)
            self.assertEqual("No native file detected", incident.recording_status)
            self.assertIsNone(incident.output_path)
            self.assertEqual([], recorder._clips)
            self.assertTrue(any("No new native video file" in line for line in statuses))
            self.assertEqual([], list(video_dir.glob("*")))
            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertEqual("failed", manifest["stages"]["native_clips"])
            self.assertIsNone(manifest["final_output"])

    def test_seek_timeout_retries_then_reports_target_and_replay_frames(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = NeverSeekingGateway(video_dir=root / "videos")
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
                seek_timeout=0.1, seek_attempts=2,
            )
            errors = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.status.connect(statuses.append)

            recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("Timed out while seeking clip 1", errors[0])
            self.assertIn("target frame 600", errors[0])
            self.assertIn("replay at 0", errors[0])
            self.assertEqual(2, len(gateway.seek_attempts))
            self.assertEqual("Failed", incident.recording_status)
            self.assertTrue(any("retrying" in line.lower() for line in statuses))

    def test_each_seek_retry_gets_a_full_timeout_window(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = FakeGateway(video_dir=root / "videos")
            recorder = NativeRecorder(
                [], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
                seek_timeout=1.5, seek_attempts=3,
            )
            timeouts: list[float] = []

            def expiring_wait(gateway, target_frame, **kwargs):
                timeouts.append(kwargs["timeout"])
                return None

            with patch.object(recorder_module, "wait_for_seek", expiring_wait):
                with self.assertRaises(IRacingConnectionError):
                    recorder._seek_and_wait(
                        gateway, 600, index=1, total=1,
                        failure_message="Timed out while seeking clip 1.",
                    )

            self.assertEqual(3, len(timeouts))
            self.assertTrue(all(1.4 <= timeout <= 1.5 for timeout in timeouts), timeouts)

    def test_inexact_seek_is_reported_and_recorded_in_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = NearbySeekGateway(video_dir=root / "videos")
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            incident.metadata["recording"] = {"start_camera_applied": True}
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.status.connect(statuses.append)

            with patch.object(recorder_module, "wait_for_seek", fast_wait_for_seek):
                recorder.run()

            self.assertEqual([], errors)
            self.assertEqual("Recorded", incident.recording_status)
            self.assertIsNotNone(incident.output_path)
            self.assertTrue(any("620" in line and "target 600" in line for line in statuses))
            recording = incident.metadata["recording"]
            self.assertEqual(600, recording["seek_target_frame"])
            self.assertEqual(620, recording["seek_actual_frame"])
            self.assertTrue(recording["seek_inexact"])
            # Existing camera metadata must survive the seek metadata update.
            self.assertTrue(recording["start_camera_applied"])

    def test_replay_that_ignores_pause_fails_before_seeking(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = IgnoredPauseGateway()
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            recorder.error.connect(errors.append)

            original_wait_until_paused = recorder_module.wait_until_paused

            def fast_wait_until_paused(gateway, **kwargs):
                kwargs["timeout"] = 0.05
                return original_wait_until_paused(gateway, **kwargs)

            with patch.object(recorder_module, "wait_until_paused", fast_wait_until_paused):
                recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("replay is still playing", errors[0].lower())
            self.assertIn("clip 1", errors[0].lower())
            self.assertEqual([], gateway.seek_attempts)
            self.assertEqual("Failed", incident.recording_status)

    def test_slow_seek_is_not_rebroadcast_after_the_wait_expires(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = FakeGateway(video_dir=root / "videos")
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
                seek_timeout=0.1, seek_attempts=2,
            )
            seek_calls: list[int] = []
            original_seek = gateway.seek_absolute_frame

            def counting_seek(frame: int) -> None:
                seek_calls.append(frame)
                original_seek(frame)

            gateway.seek_absolute_frame = counting_seek
            waits = iter([None, ReplayState(frame=600, frame_end=0, session_time=10.0,
                                            session_num=0, is_playing=False)])

            def fake_wait(gateway, target_frame, **kwargs):
                result = next(waits)
                if result is None:
                    # The first seek is still moving the play head; a retry
                    # broadcast would retarget it.
                    gateway.frame = 300
                return result

            errors = []
            recorder.error.connect(errors.append)
            with patch.object(recorder_module, "wait_for_seek", fake_wait):
                recorder.run()

            self.assertEqual([], errors)
            self.assertEqual([600], [frame for frame in seek_calls if frame == 600])
            self.assertEqual("Recorded", incident.recording_status)

    def test_unchanged_head_ahead_of_target_is_treated_as_a_dropped_seek(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = FakeGateway(video_dir=root / "videos")
            gateway.frame = 620  # previous clip ended just after this event
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)

            def dropped_seek(frame: int) -> None:
                # iRacing ignored the broadcast; the head stays at 620.
                return None

            gateway.seek_absolute_frame = dropped_seek
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
                seek_timeout=0.1, seek_attempts=2,
            )
            errors = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.status.connect(statuses.append)

            with patch.object(recorder_module, "wait_for_seek", fast_wait_for_seek):
                recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("Timed out while seeking clip 1", errors[0])
            self.assertIn("replay at 620", errors[0])
            self.assertFalse(any("settled at frame" in line for line in statuses))
            self.assertEqual("Failed", incident.recording_status)

    def test_inexact_seek_repairs_non_dict_recording_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = NearbySeekGateway(video_dir=root / "videos")
            incident = Incident(time=10.0, kind="Replay incident marker", severity="Official",
                                description="marker", frame=600)
            incident.metadata["recording"] = "corrupt"
            recorder = NativeRecorder(
                [incident], pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(root / "videos"),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            errors = []
            recorder.error.connect(errors.append)
            with patch.object(recorder_module, "wait_for_seek", fast_wait_for_seek):
                recorder.run()

            self.assertEqual([], errors)
            self.assertEqual("Recorded", incident.recording_status)
            self.assertEqual(620, incident.metadata["recording"]["seek_actual_frame"])

    def test_stop_during_ffmpeg_terminates_the_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            recorder = NativeRecorder(
                [], 0.0, 0.0, str(root / "output"), video_dir=str(root / "videos"),
                gateway_factory=lambda: None,
            )
            processes = []

            class StoppingProcess:
                def __init__(self):
                    self.returncode = None
                    self.terminated = False
                    self.killed = False

                def communicate(self, timeout=None):
                    if not self.terminated:
                        recorder._stop = True
                        raise subprocess.TimeoutExpired("ffmpeg", timeout or 0.2)
                    return "", ""

                def terminate(self):
                    self.terminated = True

                def kill(self):
                    self.killed = True

            def factory(*_args, **_kwargs):
                process = StoppingProcess()
                processes.append(process)
                return process

            with patch.object(recorder_module.subprocess, "Popen", factory):
                result = recorder._run_ffmpeg(["ffmpeg"], 10)

        self.assertIsNone(result)
        self.assertEqual(1, len(processes))
        self.assertTrue(processes[0].terminated)

    def test_successful_combine_names_file_with_timestamp_and_retains_clips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = FakeGateway(video_dir=video_dir)
            incidents = [
                Incident(time=10.0, kind="Replay incident marker", severity="Official",
                         description="one", frame=600),
                Incident(time=20.0, kind="Replay incident marker", severity="Official",
                         description="two", frame=1_200),
            ]
            recorder = NativeRecorder(
                incidents, pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            recorder._run_timestamp = "20261127_153000"

            done = []
            errors = []
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)

            def fake_run_ffmpeg(command, timeout, *, interruptible=True):
                output = Path(command[-1])
                output.write_bytes(b"combined")
                return subprocess.CompletedProcess(command, 0, "", "")

            recorder._run_ffmpeg = fake_run_ffmpeg
            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual(1, len(done))
            combined = Path(done[0])
            self.assertEqual("highlights_20261127_153000.mp4", combined.name)
            self.assertTrue(combined.exists())
            clips = sorted((root / "output").glob("clip_*.mp4"))
            self.assertEqual(2, len(clips))
            self.assertTrue(all(clip.is_file() for clip in clips))
            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("success", manifest["run_status"])
            self.assertEqual(str(combined), manifest["combined_output"])
            self.assertIsNone(manifest["final_output"])
            self.assertEqual(sorted(str(clip) for clip in clips), sorted(manifest["clips"]))

    def test_status_reports_watched_folder_and_extensions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            gateway = FakeGateway(video_dir=video_dir)
            recorder = NativeRecorder(
                [Incident(time=10.0, kind="marker", severity="Official",
                          description="marker", frame=600)],
                pre_roll=0.0, post_roll=0.0, output_dir=str(root / "output"),
                video_dir=str(video_dir), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            statuses = []
            recorder.status.connect(statuses.append)

            recorder.run()

            watched = [line for line in statuses if "watching" in line.lower()]
            self.assertEqual(1, len(watched))
            self.assertIn(str(video_dir), watched[0])
            self.assertIn(".wmv", watched[0])

    def test_single_zero_end_frame_reading_does_not_end_clip(self):
        states = [
            ReplayState(frame=600, frame_end=100, session_time=10.0, session_num=0, is_playing=True),
            ReplayState(frame=600, frame_end=0, session_time=10.0, session_num=0, is_playing=True),
            ReplayState(frame=1_200, frame_end=0, session_time=20.0, session_num=0, is_playing=True),
        ]

        class StubGateway:
            def __init__(self):
                self.polls = 0

            def replay_state(self) -> ReplayState:
                state = states[min(self.polls, len(states) - 1)]
                self.polls += 1
                return state

        recorder = NativeRecorder([], pre_roll=0, post_roll=0,
                                  output_dir="", video_dir="", settle_seconds=0.0)
        gateway = StubGateway()
        reached_end, _handoff = recorder._wait_for_end_frame(gateway, 1_200, 0)
        self.assertTrue(reached_end)
        # The lone zero was not enough: the third reading was still consumed.
        self.assertEqual(3, gateway.polls)


class NativeVideoWatcherTests(unittest.TestCase):
    @staticmethod
    def _write(path: Path, *, mtime: float, size: int) -> None:
        path.write_bytes(b"x" * size)
        os.utime(path, (mtime, mtime))

    def test_returns_new_stable_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            capture_start = time.time() - 5.0
            expected = directory / "clip.mp4"
            self._write(expected, mtime=capture_start + 1.0, size=128)

            found = NativeVideoWatcher(directory).wait_for_new_file(
                {}, timeout=1.0, stable_for=0.3, capture_started_at=capture_start
            )

            self.assertEqual(expected, found)

    def test_default_wmv_clip_is_detected(self):
        self.assertIn(".wmv", VIDEO_EXTENSIONS)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            capture_start = time.time() - 5.0
            expected = directory / "iracing_capture.wmv"
            self._write(expected, mtime=capture_start + 1.0, size=96)

            watcher = NativeVideoWatcher(directory)
            self.assertIn(expected, watcher.snapshot())
            found = watcher.wait_for_new_file(
                {}, timeout=0.8, stable_for=0.2, capture_started_at=capture_start
            )

            self.assertEqual(expected, found)

    def test_still_growing_file_is_not_returned_on_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            capture_start = time.time() - 5.0
            path = directory / "growing.mp4"
            mtime_ns = int((capture_start + 1.0) * 1_000_000_000)

            def growing_snapshot():
                growing_snapshot.polls += 1
                # The size changes on every poll, so the file never stabilizes.
                return {path: (mtime_ns, 100 * growing_snapshot.polls)}

            growing_snapshot.polls = 0
            watcher = NativeVideoWatcher(directory)
            with patch.object(watcher, "snapshot", side_effect=growing_snapshot):
                found = watcher.wait_for_new_file(
                    {}, timeout=0.6, stable_for=0.3, capture_started_at=capture_start
                )

            self.assertIsNone(found)
            self.assertGreater(growing_snapshot.polls, 1)

    def test_file_modified_before_capture_start_is_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            capture_start = time.time()
            stale = directory / "previous_capture.mp4"
            self._write(stale, mtime=capture_start - 30.0, size=64)

            found = NativeVideoWatcher(directory).wait_for_new_file(
                {}, timeout=0.4, stable_for=0.1, capture_started_at=capture_start
            )

            self.assertIsNone(found)

    def test_cancellation_still_allows_final_flush(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            capture_start = time.time() - 5.0
            final = directory / "final.mp4"
            self._write(final, mtime=capture_start + 1.0, size=256)

            found = NativeVideoWatcher(directory).wait_for_new_file(
                {}, timeout=2.0, stable_for=0.2, stop_requested=lambda: True,
                capture_started_at=capture_start, cancel_grace=0.2,
            )

            self.assertEqual(final, found)


class OverlayGateway(FakeGateway):
    """Fake with camera state, SDK values and track metadata for overlays."""

    def __init__(self, video_dir: Path | None = None, *, fail_leader: bool = False,
                 fail_capture: bool = False):
        super().__init__(video_dir=video_dir)
        self.fail_leader = fail_leader
        self.fail_capture = fail_capture
        self.camera_calls: list[tuple] = []
        self.values = {
            "CamCameraState": 0x0021,
            "CamGroupNumber": 1,
            "CamCameraNumber": 0,
            "CamCarIdx": 3,
        }

    def value(self, key, default=None):
        return self.values.get(key, default)

    def track_info(self):
        return {
            "track_name": "Road America - Full Course",
            "track_display_name": "Road America",
            "track_config_name": "Full Course",
        }

    def set_auto_shot(self, enabled: bool) -> None:
        self.camera_calls.append(("auto_shot", enabled))

    def set_leader_camera(self, group: int, camera: int) -> None:
        self.camera_calls.append(("leader", group, camera))
        if self.fail_leader:
            raise IRacingConnectionError("leader camera rejected")

    def set_camera_state(self, state: int) -> None:
        self.camera_calls.append(("state", state))

    def set_car_camera(self, car_idx, group, camera) -> None:
        self.camera_calls.append(("car", car_idx, group, camera))

    def vidcap_active(self) -> bool:
        return self.capture_active

    def start_video_capture(self) -> None:
        if self.fail_capture:
            raise IRacingConnectionError("capture rejected")
        super().start_video_capture()


class PlayingReplayGateway(OverlayGateway):
    """Replay was playing at a known frame/camera before the run started.

    The snapshot read must not advance the head: iRacing reports the frame the
    user left the replay on, and that is what the run has to restore.
    """

    def __init__(self, video_dir: Path | None = None, *, fail_restore_seek=False,
                 fail_camera_state=False):
        super().__init__(video_dir=video_dir)
        self.frame = 900
        self.playing = True
        self.values = {
            "CamCameraState": 0x0021,
            "CamGroupNumber": 3,
            "CamCameraNumber": 2,
            "CamCarIdx": 4,
        }
        self.fail_restore_seek = fail_restore_seek
        self.fail_camera_state = fail_camera_state
        self.restore_seek_failures = 0
        self._snapshot_read = False

    def replay_state(self) -> ReplayState:
        if not self._snapshot_read:
            self._snapshot_read = True
            return ReplayState(
                frame=self.frame, frame_end=self.total_frames - self.frame,
                session_time=self.frame / 60.0, session_num=0,
                is_playing=True, camera_car_idx=self.camera_car_idx,
            )
        return super().replay_state()

    def seek_absolute_frame(self, frame: int) -> None:
        if self.fail_restore_seek and frame == 900:
            self.restore_seek_failures += 1
            raise IRacingConnectionError("restore seek rejected")
        super().seek_absolute_frame(frame)

    def set_camera_state(self, state: int) -> None:
        if self.fail_camera_state:
            raise IRacingConnectionError("camera state rejected")
        super().set_camera_state(state)


class SecondEventFailureGateway(OverlayGateway):
    """Native capture fails for the Event at one specific replay frame."""

    def __init__(self, video_dir: Path | None = None, *, fail_frame=1_200):
        super().__init__(video_dir=video_dir)
        self.fail_frame = fail_frame
        self.failed_frames: list[int] = []

    def start_video_capture(self) -> None:
        if self.frame == self.fail_frame:
            self.failed_frames.append(self.frame)
            raise IRacingConnectionError("capture rejected")
        super().start_video_capture()


class SamplingGateway(FakeGateway):
    """Advances replay frames and rotates the leader every other poll."""

    def __init__(self):
        super().__init__()
        # replay_state() advances the index before each sample; the first two
        # polls confirm the initial leader, then two polls confirm the change.
        self.sequence = [[0, 1, 2], [0, 1, 2], [0, 1, 2], [0, 2, 1], [0, 2, 1]]
        self.index = 0
        self.frame = 0
        self.playing = True

    def replay_state(self) -> ReplayState:
        state = super().replay_state()
        self.index += 1
        return ReplayState(
            frame=state.frame,
            frame_end=state.frame_end,
            session_time=state.session_time,
            session_num=0,
            is_playing=True,
            camera_car_idx=-1,
        )

    def value(self, key, default=None):
        if key == "CarIdxPosition":
            return self.sequence[min(self.index, len(self.sequence) - 1)]
        if key == "ReplayFrameNum":
            return self.frame
        if key == "ReplaySessionTime":
            return self.frame / 60.0
        if key in ("CarIdxLapDistPct", "CarIdxLap", "CarIdxLapCompleted"):
            return [0.0, 0.9, 0.8]
        return default


def fake_combine_ffmpeg(command, timeout, *, interruptible=True):
    """Stand in for the native combine steps without spawning FFmpeg."""

    Path(command[-1]).write_bytes(b"combined")
    return subprocess.CompletedProcess(command, 0, "", "")


def fake_overlay_ffmpeg(command, timeout, *, interruptible=True):
    """Fake every FFmpeg call made by the combine *and* the real renderer."""

    if "-version" in command:
        return subprocess.CompletedProcess(command, 0, "ffmpeg version 7.0-test", "")
    if "-filters" in command:
        return subprocess.CompletedProcess(command, 0, " ass\n scale\n", "")
    if "-i" in command and "-y" not in command:
        # Renderer geometry probe: keep the native clip untouched.
        return subprocess.CompletedProcess(
            command, 1, "", "Stream #0:0: Video: wmv, 1280x720, 60 fps"
        )
    output = Path(command[-1])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"rendered video")
    return subprocess.CompletedProcess(command, 0, "", "")


def make_incident(frame: int = 600) -> Incident:
    return Incident(
        time=frame / 60.0,
        kind="Replay incident marker",
        severity="Official",
        description="overlay test",
        frame=frame,
    )


class OverlayRecorderTests(RecorderTestCase):
    def setUp(self):
        super().setUp()
        self._original_watcher = recorder_module.NativeVideoWatcher
        recorder_module.NativeVideoWatcher = ImmediateWatcher

    def tearDown(self):
        recorder_module.NativeVideoWatcher = self._original_watcher
        super().tearDown()

    def test_broll_pass_captures_file_and_restores_camera(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            video_dir.mkdir(parents=True)
            gateway = OverlayGateway(video_dir=video_dir)
            recorder = NativeRecorder(
                [], 0.0, 0.0, str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
                broll_enabled=True, broll_seconds=1.0,
            )
            statuses = []
            recorder.status.connect(statuses.append)

            broll = recorder._record_broll(gateway, [(ImmediateWatcher(video_dir), video_dir)])

            self.assertIsNotNone(broll)
            self.assertTrue(broll.is_file())
            self.assertEqual("broll_1.mp4", broll.name)
            self.assertEqual(recorder.broll_path, broll)
            self.assertIn(("auto_shot", False), gateway.camera_calls)
            self.assertIn(("leader", 1, 0), gateway.camera_calls)
            self.assertIn(("state", 0x21), gateway.camera_calls)
            self.assertIn(("car", 3, 1, 0), gateway.camera_calls)
            self.assertFalse(gateway.capture_active)
            self.assertTrue(any("B-roll saved" in line for line in statuses))

    def test_broll_camera_or_capture_failure_is_non_fatal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            video_dir.mkdir(parents=True)
            gateway = OverlayGateway(video_dir=video_dir, fail_capture=True)
            recorder = NativeRecorder(
                [], 0.0, 0.0, str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
                broll_enabled=True, broll_seconds=1.0,
            )
            statuses = []
            recorder.status.connect(statuses.append)

            self.assertIsNone(
                recorder._record_broll(gateway, [(ImmediateWatcher(video_dir), video_dir)])
            )
            self.assertIsNone(recorder.broll_path)
            self.assertFalse(gateway.capture_active)
            self.assertTrue(any("unavailable" in line.lower() for line in statuses))

    def test_successful_run_restores_replay_position_and_camera_found_before_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = PlayingReplayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1_200)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            done = []
            errors = []
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)

            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual(1, len(done))
            self.assertEqual(900, gateway.frame)
            self.assertTrue(gateway.playing)
            self.assertIn(("state", 0x21), gateway.camera_calls)
            self.assertIn(("car", 4, 3, 2), gateway.camera_calls)
            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("success", manifest["run_status"])

    def test_stop_safely_restores_replay_position_and_camera_without_resuming_playback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = PlayingReplayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1_200)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            original_record = recorder._record_one

            def record_and_stop(*args, **kwargs):
                clip = original_record(*args, **kwargs)
                recorder._stop = True
                return clip

            recorder._record_one = record_and_stop
            cancelled = []
            recorder.cancelled.connect(cancelled.append)

            recorder.run()

            self.assertEqual(1, len(cancelled))
            self.assertEqual(900, gateway.frame)
            self.assertFalse(gateway.playing)
            self.assertIn(("state", 0x21), gateway.camera_calls)
            self.assertIn(("car", 4, 3, 2), gateway.camera_calls)
            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("stopped", manifest["run_status"])

    def test_cleanup_restore_failures_are_logged_without_failing_the_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = PlayingReplayGateway(
                root / "videos", fail_restore_seek=True, fail_camera_state=True
            )
            recorder = NativeRecorder(
                [make_incident(600)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            statuses = []
            errors = []
            done = []
            recorder.status.connect(statuses.append)
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)

            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual(1, len(done))
            self.assertEqual(1, gateway.restore_seek_failures)
            self.assertIn(
                "Could not restore replay position after the run: restore seek rejected",
                statuses,
            )
            self.assertIn(
                "Could not restore the camera state after the run: camera state rejected",
                statuses,
            )
            # A rejected camera-state broadcast does not skip the car camera.
            self.assertIn(("car", 4, 3, 2), gateway.camera_calls)
            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("success", manifest["run_status"])

    def test_sampler_runs_inside_the_existing_replay_poll_loop(self):
        recorder = NativeRecorder([], 0.0, 0.0, "", video_dir="", settle_seconds=0.0)
        gateway = SamplingGateway()
        incident = make_incident()
        samples: list = []

        reached, _handoff = recorder._wait_for_end_frame(
            gateway, 240, 0,
            sampler=StandingsSampler(), samples=samples,
            driver_names={1: "Alice", 2: "Bob"}, incident=incident,
        )

        self.assertTrue(reached)
        self.assertEqual(4, len(samples))
        self.assertEqual(1, len(incident.lead_changes))
        change = incident.lead_changes[0]
        self.assertEqual(1, change.previous_leader_idx)
        self.assertEqual(2, change.new_leader_idx)
        self.assertGreaterEqual(change.frame, 0)

    def test_post_combine_hook_runs_for_normal_stop_and_second_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            incidents = [make_incident(600), make_incident(1200)]
            recorder = NativeRecorder(
                incidents, 0.0, 0.0, str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: OverlayGateway(video_dir),
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            with patch.object(recorder, "_post_combine", wraps=recorder._post_combine) as hook:
                recorder.run()
            self.assertEqual(1, hook.call_count)
            self.assertFalse(hook.call_args.kwargs.get("force", False))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video_dir = root / "videos"
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0,
                str(root / "output"), video_dir=str(video_dir), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(video_dir),
            )
            original_record = recorder._record_one

            def record_and_stop(*args, **kwargs):
                clip = original_record(*args, **kwargs)
                recorder._stop = True
                return clip

            recorder._record_one = record_and_stop
            with patch.object(recorder, "_post_combine", wraps=recorder._post_combine) as hook:
                recorder.run()
            self.assertTrue(any(call.kwargs.get("force") for call in hook.call_args_list))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir(parents=True)
            combined = output / "highlights_force.mp4"
            combined.write_bytes(b"combined")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0,
                str(output), video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
            )
            attempts = []

            def stop_during_combine(*_args, **_kwargs):
                attempts.append(1)
                if len(attempts) == 1:
                    recorder._stop = True
                    return None
                return combined

            recorder._combine_clips = stop_during_combine
            with patch.object(recorder, "_post_combine", wraps=recorder._post_combine) as hook:
                recorder.run()
            # A stop detected immediately after the combine gets exactly one
            # forced presentation pass, never a non-forced call that could
            # mistake the Combined video for a Final video.
            self.assertEqual(1, hook.call_count)
            self.assertTrue(hook.call_args.kwargs.get("force", False))

    def test_stop_between_combine_and_presentation_reports_the_final_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            final = output / "highlights.mp4"
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1_200)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=True,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            original_combine = recorder._combine_clips

            def combine_then_stop(*args, **kwargs):
                result = original_combine(*args, **kwargs)
                recorder._stop = True
                return result

            recorder._combine_clips = combine_then_stop

            def fake_render_all(self, plan, incidents, broll, raw, sample_clip=None):
                final.write_bytes(b"Final video")
                return RenderResult(True, True, [], True, str(final), "")

            cancelled = []
            statuses = []
            done = []
            errors = []
            recorder.cancelled.connect(cancelled.append)
            recorder.status.connect(statuses.append)
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)
            with patch.object(recorder_module.OverlayRenderer, "render_all", fake_render_all):
                recorder.run()

            self.assertEqual([], errors)
            self.assertEqual([], done)
            self.assertEqual([str(final)], cancelled)
            self.assertTrue(final.is_file())
            self.assertIn(f"Final video created: {final}", statuses)
            self.assertFalse(any("Highlight output created" in s for s in statuses))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("stopped", manifest["run_status"])
            self.assertEqual(str(final), manifest["final_output"])
            self.assertEqual("success", manifest["stages"]["presentation"])

    def test_stop_between_combine_and_presentation_without_a_final_video_explains_the_skip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1_200)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=True,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            original_combine = recorder._combine_clips

            def combine_then_stop(*args, **kwargs):
                result = original_combine(*args, **kwargs)
                recorder._stop = True
                return result

            recorder._combine_clips = combine_then_stop
            cancelled = []
            statuses = []
            done = []
            errors = []
            recorder.cancelled.connect(cancelled.append)
            recorder.status.connect(statuses.append)
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)
            failed = RenderResult(attempted=True, error="no libass")
            with patch.object(recorder_module.OverlayRenderer, "render_all", return_value=failed):
                recorder.run()

            self.assertEqual(1, len(errors))
            self.assertEqual([], done)
            self.assertEqual(1, len(cancelled))
            self.assertFalse((output / "highlights.mp4").exists())
            self.assertTrue(any(
                "Overlay stage skipped or failed; no Final video was created." in s
                for s in statuses
            ))
            self.assertTrue(any("Overlay presentation failed" in s for s in statuses))
            self.assertTrue(any("Combined video created:" in s for s in statuses))
            self.assertFalse(any("Highlight output created" in s for s in statuses))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertIsNone(manifest["final_output"])
            self.assertEqual(cancelled[0], manifest["combined_output"])
            self.assertTrue(Path(manifest["combined_output"]).is_file())

    def test_missing_camera_telemetry_skips_restore_broadcasts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            class NoCameraValuesGateway(FakeGateway):
                """A gateway with camera broadcasts but no camera telemetry."""

                def __init__(self, video_dir):
                    super().__init__(video_dir=video_dir)
                    self.camera_calls = []

                def set_camera_state(self, state):
                    self.camera_calls.append(("state", state))

                def set_car_camera(self, car_idx, group, camera):
                    self.camera_calls.append(("car", car_idx, group, camera))

            gateway = NoCameraValuesGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, auto_camera=False,
            )
            recorder.run()

            self.assertEqual([], gateway.camera_calls)
            self.assertNotIn(("car", None, 1, 0), gateway.calls)

    def test_single_clip_combine_uses_the_render_hook(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            recorder = NativeRecorder(
                [make_incident(600)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
            )
            with patch.object(recorder, "_post_combine", wraps=recorder._post_combine) as hook:
                recorder.run()
            self.assertEqual(1, hook.call_count)
            raw = hook.call_args.args[0]
            self.assertIsNotNone(raw)
            self.assertTrue(Path(raw).exists())
            self.assertTrue((root / "output" / "highlight_manifest.json").exists())

    def test_failed_presentation_emits_error_and_preserves_combined_and_native_clips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir(parents=True)
            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, overlay_enabled=True,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            statuses = []
            errors = []
            done = []
            recorder.status.connect(statuses.append)
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)
            failed = RenderResult(attempted=True, error="no libass")
            with patch.object(recorder_module.OverlayRenderer, "render_all", return_value=failed):
                recorder.run()

            raw_files = list(output.glob("highlights_*.mp4"))
            self.assertEqual(1, len(raw_files))
            self.assertEqual(b"combined", raw_files[0].read_bytes())
            self.assertEqual(2, len(recorder._clips))
            self.assertTrue(all(path.exists() for path in recorder._clips))
            self.assertEqual(1, len(errors))
            self.assertEqual([], done)
            self.assertTrue(any("Overlay presentation failed" in line for line in statuses))
            self.assertTrue(any("preserved" in line.lower() for line in statuses))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(4, manifest["schema_version"])
            self.assertEqual("overlays", manifest["output_mode"])
            self.assertEqual("failed", manifest["run_status"])
            self.assertEqual("failed", manifest["stages"]["presentation"])
            self.assertEqual(str(raw_files[0]), manifest["combined_output"])
            self.assertIsNone(manifest["final_output"])

    def test_stop_safely_with_failed_presentation_reports_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, overlay_enabled=True,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            original_record = recorder._record_one

            def record_and_stop(*args, **kwargs):
                clip = original_record(*args, **kwargs)
                recorder._stop = True
                return clip

            recorder._record_one = record_and_stop
            errors = []
            done = []
            cancelled = []
            statuses = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)
            recorder.cancelled.connect(cancelled.append)
            recorder.status.connect(statuses.append)

            failed = RenderResult(attempted=True, error="no libass")
            with patch.object(recorder_module.OverlayRenderer, "render_all", return_value=failed):
                recorder.run()

            self.assertEqual(1, len(errors))
            self.assertEqual([], done)
            self.assertEqual(1, len(cancelled))
            self.assertTrue(any("Overlay presentation failed" in line for line in statuses))
            self.assertTrue(all(path.is_file() for path in recorder._clips))
            self.assertEqual(1, len(list(output.glob("highlights_*.mp4"))))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertEqual("failed", manifest["stages"]["presentation"])
            self.assertIsNone(manifest["final_output"])
            self.assertIsNotNone(manifest["combined_output"])

    def test_missing_presentation_stage_in_overlay_mode_is_not_a_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, overlay_enabled=True,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            errors = []
            done = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)

            # The Combined video succeeds, but no presentation stage is
            # recorded at all: an absent stage must not become a success.
            with patch.object(recorder, "_post_combine", return_value=None):
                recorder.run()

            self.assertEqual(1, len(errors))
            self.assertEqual([], done)
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertEqual("success", manifest["stages"]["combined_video"])
            self.assertNotEqual("success", manifest["stages"]["presentation"])
            self.assertIsNotNone(manifest["combined_output"])
            self.assertIsNone(manifest["final_output"])

    def test_missing_ffmpeg_prevents_success_in_overlay_mode_and_preserves_clips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, overlay_enabled=True,
            )
            self.force_no_ffmpeg()
            errors = []
            done = []
            recorder.error.connect(errors.append)
            recorder.done.connect(done.append)

            recorder.run()

            self.assertEqual(1, len(errors))
            self.assertIn("FFmpeg was not found", errors[0])
            self.assertEqual([], done)
            self.assertEqual(2, len(recorder._clips))
            self.assertTrue(all(path.is_file() for path in recorder._clips))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", manifest["run_status"])
            self.assertEqual("failed", manifest["stages"]["combined_video"])
            self.assertEqual("failed", manifest["stages"]["presentation"])
            self.assertIsNone(manifest["combined_output"])
            self.assertIsNone(manifest["final_output"])

    def test_manifest_records_render_plan_settings_and_track(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, overlay_enabled=True,
                event_name="Summer Cup", intro_seconds=2.0,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            final = output / "highlights.mp4"

            def fake_render_all(self, plan, incidents, broll, raw, sample_clip=None):
                final.write_bytes(b"overlay video")
                return RenderResult(True, True, [], True, str(final), "")

            with patch.object(recorder_module.OverlayRenderer, "render_all", fake_render_all):
                recorder.run()

            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(4, manifest["schema_version"])
            self.assertEqual("overlays", manifest["output_mode"])
            self.assertEqual("success", manifest["run_status"])
            self.assertEqual("success", manifest["stages"]["presentation"])
            self.assertEqual("Road America - Full Course", manifest["track_name"])
            self.assertEqual("Summer Cup", manifest["event_name"])
            self.assertIsNone(manifest["broll_clip"])
            self.assertEqual(5, manifest["overlay_settings"]["leaderboard_rows"])
            self.assertTrue(manifest["overlay_settings"]["overlay_enabled"])
            self.assertEqual(
                str(output / f"highlights_{recorder._run_timestamp}.mp4"),
                manifest["combined_output"],
            )
            self.assertEqual(str(final), manifest["final_output"])
            self.assertEqual(2, len(manifest["render_plan"]["clips"]))
            self.assertTrue(manifest["render"]["final_ok"])

    def test_real_renderer_finds_incident_titles_after_combine_rewrites_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            first = make_incident(600)
            first.kind = "Crash {first}"
            first.overlay_title = 'Title, "one"'
            second = make_incident(1200)
            second.kind = "Spin {second}"
            second.overlay_title = "Title two"
            recorder = NativeRecorder(
                [first, second], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=True, intro_seconds=1.0, broll_enabled=False,
                broll_time_offset=0.25, leaderboard_enabled=False,
                overlay_width=1280, overlay_height=720, overlay_fps=60,
            )
            recorder._run_ffmpeg = fake_overlay_ffmpeg
            done = []
            errors = []
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)

            with patch("shutil.which", side_effect=lambda name: "ffmpeg" if name == "ffmpeg" else None):
                recorder.run()

            final = output / "highlights.mp4"
            self.assertEqual([], errors)
            self.assertEqual([str(final)], done)
            self.assertTrue(final.exists())
            ass_files = sorted(output.glob("clip_*.ass"))
            self.assertEqual(2, len(ass_files))
            content = "\n".join(path.read_text(encoding="utf-8") for path in ass_files)
            for incident in (first, second):
                # The incident (not a blank fallback) must survive the combine.
                self.assertIn(ass_escape(incident.kind), content)
                self.assertIn(ass_escape(incident.overlay_title), content)
                self.assertEqual(str(final), incident.output_path)
            self.assertEqual(
                1, len(list(output.glob("highlights_*_raw.mp4")))
            )
            intro_files = sorted(output.glob("intro_*.ass"))
            self.assertEqual(1, len(intro_files))
            self.assertIn("0:00:00.25", intro_files[0].read_text(encoding="utf-8"))
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(str(final), manifest["final_output"])
            archived = list(output.glob("highlights_*_raw.mp4"))
            self.assertEqual(1, len(archived))
            self.assertEqual(str(archived[0]), manifest["combined_output"])
            self.assertTrue(archived[0].is_file())
            self.assertEqual(0.25, manifest["overlay_settings"]["broll_time_offset"])

    def test_cleared_driver_names_are_not_reseeded_during_recording(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = OverlayGateway(root / "videos")
            gateway.names = {3: "Alice"}
            untouched = make_incident(600)
            untouched.car_idx = 3
            cleared = make_incident(1200)
            cleared.car_idx = 3
            cleared.driver_names = []
            cleared.drivers_edited = True
            recorder = NativeRecorder(
                [untouched, cleared], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg

            recorder.run()

            self.assertEqual(["Alice"], untouched.driver_names)
            self.assertEqual([], cleared.driver_names)

    def test_broll_time_offset_is_exposed_to_the_renderer(self):
        recorder = NativeRecorder(
            [], 0.0, 0.0, "", video_dir="", settle_seconds=0.0,
            broll_time_offset=-1.25,
        )

        self.assertEqual(-1.25, recorder.overlay_settings.broll_time_offset)


class RetryAndSafeStopRecoveryTests(RecorderTestCase):
    def setUp(self):
        super().setUp()
        self._original_watcher = recorder_module.NativeVideoWatcher
        recorder_module.NativeVideoWatcher = ImmediateWatcher

    def tearDown(self):
        recorder_module.NativeVideoWatcher = self._original_watcher
        super().tearDown()

    def test_retry_reuses_usable_native_clips_without_rerecording(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir(parents=True)
            existing = output / "clip_001_replay_incident_marker.mp4"
            existing.write_bytes(b"native clip")

            incident = make_incident(600)
            incident.recording_status = "Recorded"
            incident.output_path = str(existing)
            incident.metadata["native_clip_path"] = str(existing)

            recorder = NativeRecorder(
                [incident], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=False,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            recorder._record_one = lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("usable Native clip should not be rerecorded")
            )

            statuses = []
            done = []
            errors = []
            recorder.status.connect(statuses.append)
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)
            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual(1, len(done))
            self.assertTrue(any("reusing existing Native clip" in line for line in statuses))
            self.assertEqual("Recorded", incident.recording_status)
            self.assertEqual(str(existing), incident.metadata["native_clip_path"])
            self.assertEqual([existing], recorder._clips)
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("success", manifest["run_status"])
            self.assertEqual(str(existing), manifest["events"][0]["metadata"]["native_clip_path"])

    def test_retry_reuses_only_usable_selected_clips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir(parents=True)
            reusable = output / "clip_001_replay_incident_marker.mp4"
            reusable.write_bytes(b"native clip")
            missing = output / "clip_missing.mp4"

            first = make_incident(600)
            first.recording_status = "Recorded"
            first.output_path = str(reusable)
            first.metadata["native_clip_path"] = str(reusable)
            second = make_incident(1200)
            second.recording_status = "Failed"
            second.output_path = str(missing)
            second.metadata["native_clip_path"] = str(missing)

            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [first, second], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway,
                overlay_enabled=False,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg
            recorded_frames = []
            original = recorder._record_one

            def track_record(gw, watchers, incident, index, total):
                recorded_frames.append(incident.frame)
                return original(gw, watchers, incident, index, total)

            recorder._record_one = track_record
            errors = []
            recorder.error.connect(errors.append)
            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual([1200], recorded_frames)
            self.assertEqual("Recorded", first.recording_status)
            self.assertEqual("Recorded", second.recording_status)
            self.assertEqual(str(reusable), first.metadata["native_clip_path"])
            self.assertTrue(Path(second.metadata["native_clip_path"]).is_file())
            self.assertEqual(recorder.combined_output, Path(first.output_path))
            self.assertEqual(recorder.combined_output, Path(second.output_path))

    def test_each_retry_attempt_writes_its_own_run_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir(parents=True)
            incident = make_incident(600)

            first = NativeRecorder(
                [incident], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=False,
            )
            first._run_ffmpeg = fake_combine_ffmpeg
            first.run()

            second = NativeRecorder(
                [incident], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=False,
            )
            second._run_ffmpeg = fake_combine_ffmpeg
            second.run()

            manifests = sorted(output.glob("highlight_manifest*.json"))
            self.assertEqual(
                ["highlight_manifest.json", "highlight_manifest_1.json"],
                [path.name for path in manifests],
            )
            first_manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
            second_manifest = json.loads(manifests[1].read_text(encoding="utf-8"))
            self.assertEqual("success", first_manifest["run_status"])
            self.assertEqual("success", second_manifest["run_status"])
            self.assertNotEqual(first_manifest["created_at"], "")

    def test_successful_retry_does_not_overwrite_existing_final_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir(parents=True)
            existing_final = output / "highlights.mp4"
            existing_final.write_bytes(b"original final")
            incident = make_incident(600)

            recorder = NativeRecorder(
                [incident], 0.0, 0.0, str(output),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: OverlayGateway(root / "videos"),
                overlay_enabled=True,
            )
            recorder._run_ffmpeg = fake_combine_ffmpeg

            def fake_render_all(self, plan, incidents, broll, raw, sample_clip=None):
                archived = output / f"{raw.stem}_raw{raw.suffix}"
                if raw.exists():
                    raw.replace(archived)
                else:
                    archived.write_bytes(b"combined")
                self.last_combined_output = archived
                target = self._output_path("highlights", ".mp4")
                target.write_bytes(b"retry final")
                return RenderResult(True, True, [], True, str(target), str(archived), "")

            done = []
            errors = []
            recorder.done.connect(done.append)
            recorder.error.connect(errors.append)
            with patch.object(recorder_module.OverlayRenderer, "render_all", fake_render_all):
                recorder.run()

            self.assertEqual([], errors)
            self.assertEqual(1, len(done))
            self.assertEqual(b"original final", existing_final.read_bytes())
            retry_final = output / "highlights_1.mp4"
            self.assertEqual(b"retry final", retry_final.read_bytes())
            self.assertEqual(str(retry_final), done[0])
            manifest = json.loads((output / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(str(retry_final), manifest["final_output"])

    def test_stop_safely_is_never_reported_as_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gateway = OverlayGateway(root / "videos")
            recorder = NativeRecorder(
                [make_incident(600), make_incident(1200)], 0.0, 0.0, str(root / "output"),
                video_dir=str(root / "videos"), settle_seconds=0.0,
                gateway_factory=lambda: gateway, overlay_enabled=False,
            )
            original = recorder._record_one

            def record_and_stop(*args, **kwargs):
                clip = original(*args, **kwargs)
                recorder._stop = True
                return clip

            recorder._record_one = record_and_stop
            recorder._run_ffmpeg = fake_combine_ffmpeg
            done = []
            cancelled = []
            errors = []
            recorder.done.connect(done.append)
            recorder.cancelled.connect(cancelled.append)
            recorder.error.connect(errors.append)
            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual([], done)
            self.assertEqual(1, len(cancelled))
            self.assertEqual("stopped", recorder.run_status)
            self.assertNotEqual("success", recorder.run_status)
            manifest = json.loads((root / "output" / "highlight_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("stopped", manifest["run_status"])


if __name__ == "__main__":
    unittest.main()
