import unittest
from unittest.mock import patch

from app.core.models import Incident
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

    _official_scan_error = MainWindow._official_scan_error
    _official_scan_complete = MainWindow._official_scan_complete
    _hint_scan_error = MainWindow._hint_scan_error
    _hint_scan_finished = MainWindow._hint_scan_finished
    _start_official_scan = MainWindow._start_official_scan
    _start_hint_scan = MainWindow._start_hint_scan
    _stop_all = MainWindow._stop_all
    _jump_to_selected = MainWindow._jump_to_selected
    _jump_done = MainWindow._jump_done
    _jump_error = MainWindow._jump_error
    _jump_finished = MainWindow._jump_finished

    def __init__(self):
        self.connection_status = FakeWidget()
        self.progress = FakeWidget()
        self.stop_btn = FakeWidget()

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
        self.scanner = None
        self.hint_scanner = None
        self.race_start_scanner = None
        self.jump_worker = None
        self.recorder = None
        self._official_scan_failed = False
        self._hint_scan_failed = False

    def _save_settings(self, announce=True):
        return None

    def _clear_events(self):
        return None

    def _begin_activity(self, activity):
        self._activity = activity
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

    def _official_progress(self, count, limit):
        return None

    def _on_telemetry_sample(self, sample):
        return None

    def _selected_event(self):
        return self.selected_event

    def _camera_group_value(self, combo):
        return 1


class ScanStatusTests(unittest.TestCase):
    @staticmethod
    def _event():
        return Incident(time=1.0, kind="Replay incident marker", severity="Official",
                        description="marker", frame=60, source="iRacing replay marker")

    def test_cancelled_official_scan_reports_cancelled_not_ready(self):
        window = StubWindow()
        window._official_scan_complete(([self._event()], True))

        self.assertEqual("Scan cancelled", window.connection_status.text)
        self.assertEqual(1, len(window.incidents))
        self.assertTrue(any("cancelled" in line.lower() for line in window.logs))
        self.assertFalse(any("Replay markers ready" == line for line in [window.connection_status.text]))

    def test_failed_official_scan_does_not_report_success(self):
        window = StubWindow()
        window._official_scan_error("SDK unavailable")
        window._official_scan_complete([self._event()])

        self.assertEqual("Official scan failed", window.connection_status.text)
        self.assertEqual([], window.incidents)
        self.assertFalse(any("Official scan complete" in line for line in window.logs))
        self.assertFalse(any("Found 0 event" in line for line in window.logs))
        self.assertEqual(["official"], window.finished)

    def test_successful_official_scan_still_reports_found_count(self):
        window = StubWindow()
        window._official_scan_complete([self._event()])

        self.assertEqual("Replay markers ready", window.connection_status.text)
        self.assertEqual(1, len(window.incidents))
        self.assertTrue(any("Found 1 event(s)" in line for line in window.logs))

    def test_official_scan_start_clears_previous_failure(self):
        window = StubWindow()
        window._official_scan_error("SDK unavailable")
        with patch.object(main_window_module, "OfficialIncidentScanner", FakeScanner):
            window._start_official_scan()

        self.assertFalse(window._official_scan_failed)
        self.assertEqual(["official"], window.activities)

    def test_failed_hint_scan_does_not_report_success(self):
        window = StubWindow()
        window._hint_scan_error("SDK unavailable")
        window._hint_scan_finished()

        self.assertEqual("Hint scan failed", window.connection_status.text)
        self.assertFalse(any("Telemetry hint scan complete" in line for line in window.logs))

    def test_successful_hint_scan_still_reports_completion(self):
        window = StubWindow()
        window._hint_scan_finished()

        self.assertEqual("Event review ready", window.connection_status.text)
        self.assertTrue(any("Telemetry hint scan complete" in line for line in window.logs))

    def test_hint_scan_start_clears_previous_failure(self):
        window = StubWindow()
        window._hint_scan_error("SDK unavailable")
        captured = {}

        def scanner_factory(**kwargs):
            captured.update(kwargs)
            return FakeScanner()

        with patch.object(main_window_module, "TelemetryHintScanner", scanner_factory):
            window._start_hint_scan()

        self.assertFalse(window._hint_scan_failed)
        self.assertEqual(16, captured["playback_speed"])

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


if __name__ == "__main__":
    unittest.main()
