import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QUrl

from app.core.models import Incident
from app.core.replay_marker_scan import (
    STOP_CANCELLED,
    STOP_END_OF_TAPE,
    STOP_ERROR,
    STOP_FALLBACK_STOP,
    STOP_LIMIT_REACHED,
    ReplayMarkerScanResult,
)
from app.core.settings import AppSettings
from app.gui import main_window as main_window_module
from app.gui.main_window import MainWindow


class FakeWidget:
    def __init__(self, text=""):
        self.text = text
        self.ranges = []
        self.values = []
        self.enabled = None

    def setText(self, text):
        self.text = text

    def setRange(self, start, end):
        self.ranges.append((start, end))

    def setValue(self, value):
        self.values.append(value)

    def setEnabled(self, enabled):
        self.enabled = enabled


class FakeSpinBox(FakeWidget):
    def value(self):
        return 1


class FakeCheckBox(FakeWidget):
    def isChecked(self):
        return False


class LineEditStub(FakeWidget):
    """Behaves like QLineEdit, whose text is a method rather than a field."""

    def __init__(self, text=""):
        super().__init__()
        del self.text  # expose the text() method instead of FakeWidget's field
        self._text = text

    def text(self):
        return self._text

    def setText(self, text):
        self._text = text


class FakeSignal:
    def connect(self, slot):
        return None


class FakeScanner:
    status = FakeSignal()
    incident_found = FakeSignal()
    progress = FakeSignal()
    error = FakeSignal()
    scan_complete = FakeSignal()
    finished_scan = FakeSignal()
    sample_ready = FakeSignal()

    def __init__(self, *args, **kwargs):
        self.started = False
        self.kwargs = kwargs
        self.selected_session_nums = kwargs.get("selected_session_nums")

    def start(self):
        self.started = True


class FakeReplayMarkerScan:
    """ReplayMarkerScan double whose signals can be emitted from the test."""

    def __init__(self, *args, **kwargs):
        self.marker_found = SignalStub()
        self.completed = SignalStub()
        self.selected_session_nums = kwargs.get("selected_session_nums")
        self.started = False

    def start(self):
        self.started = True

    def isRunning(self):
        return False

    def stop(self):
        return None


class FakePreflightWorker:
    """Preflight double whose signals can be emitted from the test."""

    def __init__(self, *args, **kwargs):
        self.status = SignalStub()
        self.checked = SignalStub()
        self.error = SignalStub()
        self.finished = SignalStub()
        self.started = False

    def start(self):
        self.started = True


class _SettingsStoreStub:
    """Returns overlay settings without touching disk."""

    def load(self):
        return AppSettings(event_name="Final", overlay_enabled=True, broll_enabled=True)


class FakeRecorder:
    """NativeRecorder double with Qt-style signals for status wiring tests."""

    def __init__(self, *args, **kwargs):
        self.status = SignalStub()
        self.progress = SignalStub()
        self.event_done = SignalStub()
        self.error = SignalStub()
        self.done = SignalStub()
        self.cancelled = SignalStub()
        self.finished = SignalStub()
        self.started = False

    def start(self):
        self.started = True


class SignalStub:
    """Minimal Qt-style signal that records and invokes connected slots."""

    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class CancellableWorker:
    """Jump worker double: stopping it leads to QThread's finished signal."""

    def __init__(self):
        self.finished = SignalStub()
        self.status = SignalStub()
        self.done = SignalStub()
        self.error = SignalStub()
        self.stopped = False
        self.running = True

    def isRunning(self):
        return self.running

    def start(self):
        self.running = True

    def stop(self):
        self.stopped = True

    def finish(self):
        self.running = False
        self.finished.emit()


class StubWindow:
    """Exercise MainWindow handlers without creating Qt widgets or settings."""

    _race_start_progress = MainWindow._race_start_progress
    _official_marker_found = MainWindow._official_marker_found
    _official_scan_complete = MainWindow._official_scan_complete
    _hint_scan_error = MainWindow._hint_scan_error
    _hint_scan_finished = MainWindow._hint_scan_finished
    _start_official_scan = MainWindow._start_official_scan
    _start_hint_scan = MainWindow._start_hint_scan
    _start_preflight = MainWindow._start_preflight
    _preflight_checked = MainWindow._preflight_checked
    _preflight_error = MainWindow._preflight_error
    _start_recording = MainWindow._start_recording
    _record_status = MainWindow._record_status
    _record_progress = MainWindow._record_progress
    _record_event_done = MainWindow._record_event_done
    _record_error = MainWindow._record_error
    _record_done = MainWindow._record_done
    _record_cancelled = MainWindow._record_cancelled
    _record_thread_finished = MainWindow._record_thread_finished
    _stop_all = MainWindow._stop_all
    _jump_to_selected = MainWindow._jump_to_selected
    _jump_done = MainWindow._jump_done
    _jump_error = MainWindow._jump_error
    _jump_finished = MainWindow._jump_finished
    _on_telemetry_sample = MainWindow._on_telemetry_sample
    _new_detector = MainWindow._new_detector
    _selected_session_nums_for_scan = MainWindow._selected_session_nums_for_scan
    _selected_scan_session_nums = MainWindow._selected_scan_session_nums
    _discovery_ready = MainWindow._discovery_ready
    _discovery_unavailable_reason = MainWindow._discovery_unavailable_reason

    def _rebuild_event_table(self):
        return None

    def _reapply_driver_filter(self):
        return None

    def _refresh_driver_inventory(self, driver_names):
        self.driver_inventory = {}

    def __init__(self):
        self.connection_status = FakeWidget()
        self.progress = FakeWidget()
        self.stop_btn = FakeWidget()
        self.detected_track = FakeWidget()
        self.video_dir = LineEditStub()
        self.output = LineEditStub("C:/highlights")
        self.pre = FakeSpinBox()
        self.post = FakeSpinBox()
        self.settings_store = _SettingsStoreStub()

        self.auto_camera = FakeCheckBox()
        self.camera_group = FakeSpinBox()
        self.camera_group_combo = FakeWidget()
        self.camera_index = FakeSpinBox()
        self.race_start_camera_combo = FakeWidget()
        self.race_start_scan_btn = FakeWidget()
        self.mark_race_start_btn = FakeWidget()
        self.mark_race_corner_btn = FakeWidget()
        self.clear_race_marks_btn = FakeWidget()
        self.refresh_cameras_btn = FakeWidget()
        self.selected_event = None
        self.incidents = []
        self.logs = []
        self.errors = []
        self.finished = []
        self.activities = []
        self._activity = None
        self._stop_requested = False
        self.scanner = None
        self.hint_scanner = None
        self.race_start_scanner = None
        self.jump_worker = None
        self.recorder = None
        self._official_markers_accepted = 0
        self._hint_scan_failed = False
        self._current_settings = AppSettings()
        self._driver_names = {}
        self._session_options = []
        self._session_checkboxes = {}
        self._scan_sessions_mode = "current"
        self._scan_session_nums = []
        self._current_replay_session_num = None
        self._iracing_ready = False
        self._connection_state = "not_connected"

    def _set_connection_state(self, state):
        self._connection_state = state

    def _save_settings(self, announce=True):
        return None

    def _clear_events(self):
        return None

    def _begin_activity(self, activity):
        self._activity = activity
        self._stop_requested = False
        self.activities.append(activity)

    def _show_error(self, message):
        self.errors.append(message)

    def _log(self, message):
        self.logs.append(message)

    def _finish_activity(self, activity):
        if self._activity == activity:
            self._activity = None
        self.finished.append(activity)

    def _add_event(self, event):
        self.incidents.append(event)

    def _selected_event(self):
        return self.selected_event

    def _camera_group_value(self, combo):
        return 1


class ErrorDialogWindow(StubWindow):
    """StubWindow with the real dialog handler, without constructing Qt widgets."""

    _show_error = MainWindow._show_error


class ScanStatusTests(unittest.TestCase):
    def test_race_start_progress_logs_sample_count_not_replay_markers(self):
        window = StubWindow()
        window._race_start_progress(3, 10)

        self.assertEqual(["Collected 3 Race start sample(s)…"], window.logs)

    @staticmethod
    def _event():
        return Incident(time=1.0, kind="Replay incident marker", severity="Official",
                        description="marker", frame=60, source="iRacing replay marker")

    def test_marker_found_adds_events_and_logs_accepted_progress(self):
        window = StubWindow()
        first, second = self._event(), self._event()

        window._official_marker_found(first)
        window._official_marker_found(second)

        self.assertEqual([first, second], window.incidents)
        self.assertEqual(
            ["Found 1 replay marker(s)…", "Found 2 replay marker(s)…"], window.logs
        )
        self.assertEqual(2, window._official_markers_accepted)
        self.assertEqual([], window.progress.values)

    def test_cancelled_official_scan_keeps_events_already_added(self):
        window = StubWindow()
        window._official_marker_found(self._event())
        window._official_scan_complete(ReplayMarkerScanResult(STOP_CANCELLED, (1,)))

        self.assertEqual("Scan cancelled", window.connection_status.text)
        self.assertEqual(1, len(window.incidents))
        self.assertTrue(any("cancelled" in line.lower() for line in window.logs))
        self.assertFalse(any("Replay markers ready" == line for line in [window.connection_status.text]))
        self.assertEqual([100], window.progress.values)

    def test_error_result_reports_the_scan_detail_and_not_success(self):
        window = StubWindow()
        window._official_scan_complete(
            ReplayMarkerScanResult(STOP_ERROR, (), "SDK unavailable")
        )

        self.assertEqual("Replay marker scan failed", window.connection_status.text)
        self.assertEqual(["SDK unavailable"], window.errors)
        self.assertEqual([], window.incidents)
        self.assertFalse(any("Replay marker scan complete" in line for line in window.logs))
        self.assertEqual(["official"], window.finished)

    def test_successful_official_scan_still_reports_found_count(self):
        for stop_reason in (STOP_END_OF_TAPE, STOP_FALLBACK_STOP):
            with self.subTest(stop_reason=stop_reason):
                window = StubWindow()
                window._official_marker_found(self._event())
                window._official_scan_complete(ReplayMarkerScanResult(stop_reason, (1,)))

                self.assertEqual("Replay markers ready", window.connection_status.text)
                self.assertEqual(1, len(window.incidents))
                self.assertTrue(any("Found 1 event(s)" in line for line in window.logs))

    def test_limit_reached_status_comes_from_the_stop_reason(self):
        window = StubWindow()
        window._official_scan_complete(ReplayMarkerScanResult(STOP_LIMIT_REACHED, (1,)))

        self.assertEqual("Replay marker limit reached", window.connection_status.text)
        self.assertEqual([], window.incidents)
        self.assertEqual(["official"], window.finished)

    def test_official_scan_start_wires_the_replay_marker_scan_seam(self):
        window = StubWindow()
        window._iracing_ready = True
        window._official_markers_accepted = 7
        scanners = []

        def scanner_factory(*args, **kwargs):
            scanner = FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        with patch.object(main_window_module, "ReplayMarkerScan", scanner_factory):
            window._start_official_scan()

        self.assertEqual(0, window._official_markers_accepted)
        self.assertEqual("Finding replay markers…", window.connection_status.text)
        self.assertEqual(["official"], window.activities)
        self.assertEqual(1, len(scanners))
        self.assertTrue(scanners[0].started)
        self.assertIsNone(scanners[0].selected_session_nums)
        self.assertEqual(1, len(scanners[0].marker_found.slots))
        self.assertEqual(1, len(scanners[0].completed.slots))
        for obsolete in ("status", "incident_found", "progress", "error", "scan_complete"):
            with self.subTest(signal=obsolete):
                self.assertFalse(hasattr(scanners[0], obsolete))

    def test_failed_hint_scan_does_not_report_success(self):
        window = StubWindow()
        window._hint_scan_error("SDK unavailable")
        window._hint_scan_finished()

        self.assertEqual("Candidate scan failed", window.connection_status.text)
        self.assertFalse(any("Candidate scan complete" in line for line in window.logs))

    def test_successful_hint_scan_still_reports_completion(self):
        window = StubWindow()
        window._hint_scan_finished()

        self.assertEqual("Event review ready", window.connection_status.text)
        self.assertTrue(any("Candidate scan complete" in line for line in window.logs))

    def test_hint_scan_start_clears_previous_failure(self):
        window = StubWindow()
        window._iracing_ready = True
        window._hint_scan_error("SDK unavailable")
        captured = {}
        scanners = []

        def scanner_factory(**kwargs):
            captured.update(kwargs)
            scanner = FakeScanner()
            scanners.append(scanner)
            return scanner

        with patch.object(main_window_module, "TelemetryHintScanner", scanner_factory):
            window._start_hint_scan()

        self.assertFalse(window._hint_scan_failed)
        self.assertEqual("Scanning for candidates…", window.connection_status.text)
        self.assertEqual(16, captured["playback_speed"])
        self.assertIsNone(captured.get("selected_session_nums"))
        self.assertEqual(1, len(scanners))
        self.assertTrue(scanners[0].started)

    def test_telemetry_sample_updates_replay_progress(self):
        window = StubWindow()
        candidate = self._event()

        class DetectorStub:
            def __init__(self):
                self.events = []
                self.fed = False

            def feed(self, sample):
                if not self.fed:
                    self.events.append(candidate)
                    self.fed = True
                return self.events

        window.detector = DetectorStub()
        for frame, frame_end, expected in [(25, 75, 25), (60, 40, 60), (1, 2, 33)]:
            with self.subTest(frame=frame, frame_end=frame_end):
                window._on_telemetry_sample(
                    SimpleNamespace(frame=frame, frame_end=frame_end)
                )
                self.assertEqual(expected, window.progress.values[-1])

        self.assertEqual([(0, 100)] * 3, window.progress.ranges)
        self.assertEqual([25, 60, 33], window.progress.values)
        self.assertEqual([candidate], window.incidents)

        # A sample with no known tape length leaves the last progress intact.
        window._on_telemetry_sample(SimpleNamespace(frame=0, frame_end=0))
        self.assertEqual([25, 60, 33], window.progress.values)

    def test_show_error_logs_and_displays_a_warning(self):
        window = ErrorDialogWindow()
        with patch.object(main_window_module.QMessageBox, "warning") as warning:
            window._show_error("SDK unavailable")

        warning.assert_called_once_with(window, "irHighlights", "SDK unavailable")
        self.assertEqual(["ERROR: SDK unavailable"], window.logs)

    def test_stop_all_cancels_jump_worker_and_finished_clears_busy_state(self):
        window = StubWindow()
        window.selected_event = self._event()
        worker = CancellableWorker()
        with patch.object(main_window_module, "ReplayJumpWorker", lambda *args, **kwargs: worker):
            window._jump_to_selected()

        self.assertEqual("jump", window._activity)
        window._stop_all()
        self.assertTrue(worker.stopped)

        # A cancelled jump emits only status, so QThread.finished is the last
        # signal; the window must leave the busy state and re-enable controls.
        worker.finish()
        self.assertIsNone(window._activity)
        self.assertEqual(["jump"], window.finished)

        # done/error finish the activity on their own; the guard must not repeat it.
        window._jump_finished()
        self.assertEqual(["jump"], window.finished)

    def test_preflight_report_surfaces_detected_track_next_to_event_name(self):
        window = StubWindow()
        window._update_controls = lambda: None
        worker = FakePreflightWorker()
        with patch.object(main_window_module, "PreflightWorker", lambda *args, **kwargs: worker):
            window._start_preflight()

        worker.checked.emit({"track_name": "Road America - Full Course", "replay_loaded": True, "connected": True, "session_num": 2})

        self.assertTrue(worker.started)
        self.assertEqual("Detected: Road America - Full Course", window.detected_track.text)
        self.assertEqual("iRacing connected • replay loaded", window.connection_status.text)
        self.assertTrue(window._iracing_ready)
        self.assertEqual(2, window._current_replay_session_num)

        worker.checked.emit({"track_name": "", "connected": True, "session_num": 2})
        self.assertEqual("Detected: —", window.detected_track.text)

    def test_preflight_handlers_set_the_authoritative_connection_state(self):
        window = StubWindow()
        window._update_controls = lambda: None
        self.assertEqual("not_connected", window._connection_state)

        worker = FakePreflightWorker()
        with patch.object(main_window_module, "PreflightWorker", lambda *args, **kwargs: worker):
            window._start_preflight()
        self.assertEqual("checking", window._connection_state)
        self.assertFalse(window._iracing_ready)

        worker.checked.emit({"connected": True, "replay_loaded": True})
        self.assertEqual("connected", window._connection_state)
        self.assertTrue(window._iracing_ready)
        self.assertEqual("iRacing connected • replay loaded", window.connection_status.text)

        window._preflight_error("SDK unavailable")
        self.assertEqual("unavailable", window._connection_state)
        self.assertFalse(window._iracing_ready)

    def test_overlay_presentation_failure_status_is_logged_and_fails_the_run(self):
        window = StubWindow()
        window.incidents = [Incident(
            time=1.0, kind="Replay incident marker", severity="Official",
            description="marker", frame=60, include=True, source="iRacing replay marker",
        )]
        recorder = FakeRecorder()
        captured = {}

        def recorder_factory(*args, **kwargs):
            captured.update(kwargs)
            return recorder

        window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", recorder_factory):
            window._start_recording()

        failure = (
            "Overlay presentation failed; no Final video was created. "
            "The Combined video (C:/run/highlights.mp4) and Native clips were preserved."
        )
        recorder.status.emit(failure)

        self.assertTrue(recorder.started)
        self.assertIn(failure, window.logs)
        self.assertEqual(failure, window.logs[-1])
        self.assertEqual("Recording failed • no Final video", window.connection_status.text)
        self.assertNotIn("skipped", window.connection_status.text.lower())
        self.assertNotIn("success", window.connection_status.text.lower())
        # The status handler logs; it does not itself raise an error dialog.
        self.assertEqual([], window.errors)
        # Overlay kwargs come from the saved AppSettings, not from omitted GUI state.
        self.assertTrue(captured["overlay_enabled"])
        self.assertTrue(captured["broll_enabled"])
        self.assertEqual("Final", captured["event_name"])
        self.assertEqual("overlays", window._record_output_mode)

    def test_start_recording_stores_native_only_mode_from_getattr_default(self):
        class _NativeOnlySettingsStore(_SettingsStoreStub):
            def load(self):
                return AppSettings(event_name="", overlay_enabled=False)

        window = StubWindow()
        window.settings_store = _NativeOnlySettingsStore()
        window.incidents = [Incident(
            time=1.0, kind="Replay incident marker", severity="Official",
            description="marker", frame=60, include=True, source="iRacing replay marker",
        )]
        window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", lambda *a, **k: FakeRecorder()):
            window._start_recording()

        self.assertEqual("native_only", window._record_output_mode)

    def test_done_status_uses_final_video_in_overlay_mode(self):
        window = StubWindow()
        window._record_output_mode = "overlays"
        opened = []
        window._open_path = opened.append
        with patch.object(main_window_module.QMessageBox, "information") as information:
            window._record_done("C:/run/highlights.mp4")

        self.assertEqual("Recording complete • Final video", window.connection_status.text)
        self.assertTrue(any("Final video" in line for line in window.logs))
        self.assertIn("Final video", information.call_args.args[2])
        self.assertEqual(["C:/run/highlights.mp4"], opened)

    def test_cancelled_status_keeps_a_failed_presentation_visible(self):
        window = StubWindow()
        window._record_failed = True
        window._open_path = lambda path: None
        with patch.object(main_window_module.QMessageBox, "information") as information:
            window._record_cancelled("C:/run/highlights_20261127.mp4")

        self.assertEqual("Recording failed • no Final video", window.connection_status.text)
        self.assertTrue(any("failed stage" in line for line in window.logs))
        self.assertEqual("Recording failed", information.call_args.args[1])
        self.assertIn("promised output stage failed", information.call_args.args[2])

    def test_done_status_reports_native_only_diagnostic_combined_video(self):
        window = StubWindow()
        window._record_output_mode = "native_only"
        opened = []
        window._open_path = opened.append
        with patch.object(main_window_module.QMessageBox, "information") as information:
            window._record_done("C:/run/highlights_20261127.mp4")

        self.assertEqual("Native-only (diagnostic) run complete", window.connection_status.text)
        self.assertTrue(any(
            "Native-only (diagnostic) run complete" in line and "Combined video" in line
            for line in window.logs
        ))
        self.assertIn("Combined video", information.call_args.args[2])
        self.assertNotIn("Final video", information.call_args.args[2])
        self.assertEqual([], opened)

    def test_stopped_native_only_does_not_open_the_combined_video(self):
        window = StubWindow()
        window._record_output_mode = "native_only"
        opened = []
        window._open_path = opened.append
        with patch.object(main_window_module.QMessageBox, "information"):
            window._record_cancelled("C:/run/highlights_20261127.mp4")

        self.assertEqual([], opened)
        self.assertEqual("Recording stopped safely", window.connection_status.text)
        self.assertEqual(
            "Recording stopped safely. Preserved output: C:/run/highlights_20261127.mp4",
            window.logs[-1],
        )

    def test_stopped_overlays_opens_the_final_video_from_the_recorder(self):
        with tempfile.TemporaryDirectory() as temporary:
            final = Path(temporary) / "highlights.mp4"
            final.write_bytes(b"Final video")
            window = StubWindow()
            window._record_output_mode = "overlays"
            window.recorder = SimpleNamespace(final_output=str(final))
            opened = []
            window._open_path = opened.append
            with patch.object(main_window_module.QMessageBox, "information"):
                window._record_cancelled("C:/run/combined.mp4")

            self.assertEqual([str(final)], opened)
            self.assertEqual("Recording stopped safely", window.connection_status.text)

    def test_done_opens_the_real_final_video_path_with_a_local_file_url(self):
        with tempfile.TemporaryDirectory() as temporary:
            final = Path(temporary) / "highlights.mp4"
            final.write_bytes(b"Final video")
            window = StubWindow()
            window._record_output_mode = "overlays"
            window._open_path = lambda path: MainWindow._open_path(window, path)
            with patch.object(main_window_module.QMessageBox, "information"), \
                    patch.object(main_window_module.QDesktopServices, "openUrl") as open_url:
                window._record_done(str(final))

            open_url.assert_called_once_with(QUrl.fromLocalFile(str(final)))

    def test_record_error_is_logged_and_sets_the_failure_status(self):
        window = ErrorDialogWindow()
        with patch.object(main_window_module.QMessageBox, "warning") as warning:
            window._record_error("FFmpeg was not found")

        self.assertEqual(["ERROR: FFmpeg was not found"], window.logs)
        self.assertEqual("Recording failed", window.connection_status.text)
        warning.assert_called_once_with(window, "irHighlights", "FFmpeg was not found")


if __name__ == "__main__":
    unittest.main()
