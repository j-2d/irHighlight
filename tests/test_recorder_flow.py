import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.core import recorder as recorder_module
from app.core.models import Incident, ReplayState
from app.core.recorder import NativeRecorder, NativeVideoWatcher, VIDEO_EXTENSIONS
from app.core.sdk_client import IRacingConnectionError, OfficialIncidentScanner


class FakeClock:
    """Monotonic clock whose sleep advances time without blocking the test."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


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

    def set_incident_auto_camera(self, group: int = 1, camera: int = 0) -> None:
        self.calls.append(("auto_camera", group, camera))

    def set_incident_camera(self, group: int = 1, camera: int = 0) -> None:
        self.calls.append(("camera", group, camera))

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

    def set_incident_auto_camera(self, group: int = 1, camera: int = 0) -> None:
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


class NativeRecorderTests(unittest.TestCase):
    def setUp(self):
        self._original_watcher = recorder_module.NativeVideoWatcher
        recorder_module.NativeVideoWatcher = ImmediateWatcher

    def tearDown(self):
        recorder_module.NativeVideoWatcher = self._original_watcher

    def test_records_each_selected_incident_and_writes_manifest(self):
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
            recorder.error.connect(errors.append)

            with patch.object(recorder_module.shutil, "which", return_value=None):
                recorder.run()

            self.assertEqual([], errors)
            # Only the two included events are captured.
            self.assertEqual(2, len(recorder._clips))
            self.assertTrue(all(path.is_file() for path in recorder._clips))
            self.assertEqual("Recorded", incidents[0].recording_status)
            self.assertEqual("Pending", incidents[1].recording_status)
            self.assertEqual("Recorded", incidents[2].recording_status)
            manifest_path = output_dir / "highlight_manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(False, manifest["cancelled"])
            self.assertEqual(1.0, manifest["pre_roll_seconds"])
            self.assertEqual(1.0, manifest["post_roll_seconds"])
            self.assertEqual(str(video_dir), manifest["native_video_dir"])
            self.assertIsNone(manifest["fallback_video_dir"])
            self.assertEqual([str(path) for path in recorder._clips], manifest["clips"])
            self.assertIsNone(manifest["combined_output"])
            self.assertEqual([event.to_dict() for event in incidents], manifest["events"])
            self.assertIn("created_at", manifest)
            # Capture must be stopped and playback paused at the end.
            self.assertFalse(gateway.capture_active)
            self.assertFalse(gateway.playing)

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
            ]
            recorder = NativeRecorder(
                incidents, pre_roll=0.0, post_roll=0.0,
                output_dir=str(root / "output"), video_dir=str(video_dir),
                settle_seconds=0.0, gateway_factory=lambda: gateway,
            )
            cancelled = []
            statuses = []
            recorder.cancelled.connect(cancelled.append)
            recorder.status.connect(statuses.append)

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
            recorder.run()

        self.assertTrue(recorder.was_cancelled)
        self.assertEqual([str(combined)], cancelled)
        self.assertTrue(any("Highlight output created" in s for s in statuses))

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
            self.assertEqual(1, gateway.auto_camera_calls)
            self.assertIn(("camera", 1, 0), gateway.calls)
            self.assertTrue(any("auto-shot unavailable" in line for line in statuses))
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
            statuses = []
            recorder.error.connect(errors.append)
            recorder.status.connect(statuses.append)

            recorder.run()

            self.assertEqual([], errors)
            self.assertEqual("No native file detected", incident.recording_status)
            self.assertIsNone(incident.output_path)
            self.assertEqual([], recorder._clips)
            self.assertTrue(any("No new native video file" in line for line in statuses))
            self.assertEqual([], list(video_dir.glob("*")))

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

    def test_successful_combine_names_file_with_timestamp_and_deletes_clips(self):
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
            recorder.done.connect(done.append)
            original_run_ffmpeg = recorder._run_ffmpeg

            def fake_run_ffmpeg(command, timeout, *, interruptible=True):
                output = Path(command[-1])
                output.write_bytes(b"combined")
                return subprocess.CompletedProcess(command, 0, "", "")

            recorder._run_ffmpeg = fake_run_ffmpeg
            with patch.object(recorder_module.shutil, "which", return_value="ffmpeg"):
                recorder.run()

            self.assertEqual(1, len(done))
            final_output = Path(done[0])
            self.assertEqual("highlights_20261127_153000.mp4", final_output.name)
            self.assertTrue(final_output.exists())
            self.assertEqual([], list((root / "output").glob("clip_*.mp4")))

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


if __name__ == "__main__":
    unittest.main()
