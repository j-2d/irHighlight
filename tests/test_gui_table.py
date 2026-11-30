import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.core import settings as settings_module
from app.core.detector import SURFACE_OFF_TRACK, SURFACE_ON_TRACK
from app.core.event_identity import make_event_id
from app.core.models import Incident, TelemetrySample
from app.core.replay_marker_scan import (
    STOP_CANCELLED,
    STOP_END_OF_TAPE,
    STOP_ERROR,
    STOP_FALLBACK_STOP,
    STOP_LIMIT_REACHED,
    ReplayMarkerScanResult,
)
from app.core.sdk_client import IRacingGateway
from app.core.settings import AppSettings, SettingsStore
from app.gui import main_window as main_window_module
from app.gui.main_window import MainWindow


class _GuiSignal:
    """Qt-style signal that records slots and can emit samples from a test."""

    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class _FakePreflightWorker:
    """Preflight worker double whose signals never fire spontaneously."""

    def __init__(self, *args, **kwargs):
        self.status = _GuiSignal()
        self.checked = _GuiSignal()
        self.error = _GuiSignal()
        self.finished = _GuiSignal()
        self.started = False

    def start(self):
        self.started = True

    def isRunning(self):
        return False


class _FakeScanner:
    """Scanner double exposing all signals a Replay marker/Candidate scan wires."""

    def __init__(self, *args, **kwargs):
        self.selected_session_nums = kwargs.get("selected_session_nums")
        self.status = _GuiSignal()
        self.incident_found = _GuiSignal()
        self.progress = _GuiSignal()
        self.error = _GuiSignal()
        self.scan_complete = _GuiSignal()
        self.finished_scan = _GuiSignal()
        self.sample_ready = _GuiSignal()
        self.started = False

    def start(self):
        self.started = True

    def stop(self):
        return None

    def isRunning(self):
        return False


class _FakeReplayMarkerScan:
    """ReplayMarkerScan double: markers arrive before one completion record."""

    def __init__(self, *args, **kwargs):
        self.selected_session_nums = kwargs.get("selected_session_nums")
        self.marker_found = _GuiSignal()
        self.completed = _GuiSignal()
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def isRunning(self):
        return False


class _FakeRecorder:
    """Recorder double whose event_done signal can be driven by a test."""

    def __init__(self, *args, **kwargs):
        self.status = _GuiSignal()
        self.progress = _GuiSignal()
        self.event_done = _GuiSignal()
        self.error = _GuiSignal()
        self.done = _GuiSignal()
        self.cancelled = _GuiSignal()
        self.finished = _GuiSignal()

    def start(self):
        return None

    def stop(self):
        return None

    def isRunning(self):
        return False


class _StoppableWorker:
    """Worker double that stays running after a stop request."""

    def __init__(self):
        self.stop_calls = 0
        self.running = True

    def stop(self):
        self.stop_calls += 1

    def isRunning(self):
        return self.running


class EventTableTests(unittest.TestCase):
    """Exercise the real table with an offscreen Qt platform."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        appdata_patch = patch.dict(os.environ, {"APPDATA": self._tmp.name})
        appdata_patch.start()
        self.addCleanup(appdata_patch.stop)
        # Construction schedules a preflight worker; tests must not start it.
        with patch.object(main_window_module.QTimer, "singleShot"):
            self.window = MainWindow()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)

    @staticmethod
    def _root_layout_and_widgets(window):
        """Return the central QVBoxLayout and its direct child widgets."""

        layout = window.centralWidget().layout()
        widgets = [
            layout.itemAt(index).widget() for index in range(layout.count())
        ]
        return layout, widgets

    @staticmethod
    def _marker(**overrides):
        values = dict(
            time=10.0,
            kind="Replay incident marker",
            severity="Official",
            description="iRacing replay incident marker at frame 600.",
            frame=600,
            session_num=0,
            car_idx=3,
            driver_name="Alice",
            source="iRacing replay marker",
        )
        values.update(overrides)
        return Incident(**values)

    @staticmethod
    def _hint(**overrides):
        values = dict(
            time=10.16,
            kind="Player incident count",
            severity="High",
            description="Player incident count increased 0 → 1",
            car_idx=3,
            driver_name="Alice",
            frame=610,
            session_num=0,
            source="Player telemetry",
        )
        values.update(overrides)
        return Incident(**values)

    @staticmethod
    def _threshold_values():
        return {
            "player_incident": ("threshold_player_incident", 2),
            "offtrack": ("threshold_offtrack", 3),
            "spin": ("threshold_spin", 2.25),
            "near_miss": ("threshold_nearmiss", 0.0002),
        }

    @staticmethod
    def _telemetry(**overrides):
        values = dict(
            replay_time=100.0,
            frame=6000,
            frame_end=6000,
            player_car_idx=3,
            player_incidents=0,
            player_track_surface=SURFACE_ON_TRACK,
            speed_mps=30.0,
            yaw_rate=0.0,
            lat_accel=0.0,
            long_accel=0.0,
            car_track_surfaces=[SURFACE_ON_TRACK] * 4,
            car_lap_dist_pct=[0.1, 0.2, 0.3, 0.4],
            replay_session_num=0,
            is_replay_playing=True,
        )
        values.update(overrides)
        return TelemetrySample(**values)

    @classmethod
    def _candidate_sample(cls):
        """One sample producing Spin, Off-track and Near-miss Candidates.

        The three Candidates carry different car indexes so the table keeps
        all three rows instead of collapsing them as repeats of one car.
        """

        return cls._telemetry(
            replay_time=101.0,
            frame=6060,
            yaw_rate=1.4,
            car_track_surfaces=[
                SURFACE_ON_TRACK, SURFACE_ON_TRACK,
                SURFACE_OFF_TRACK, SURFACE_ON_TRACK,
            ],
            car_lap_dist_pct=[0.5, 0.5001, 0.6, 0.7],
        )

    def test_columns_show_driver_and_evidence_and_keep_event_ids(self):
        headers = [
            self.window.table.horizontalHeaderItem(column).text()
            for column in range(self.window.table.columnCount())
        ]
        self.assertEqual(
            ["Include", "Frame", "Replay time", "Drivers", "Type",
             "Provenance", "Severity", "Evidence", "Status"],
            headers,
        )

        event = self._marker()
        self.window._add_event(event)

        self.assertEqual("Alice", self.window.table.item(0, 3).text())
        self.assertEqual("Replay incident marker", self.window.table.item(0, 4).text())
        self.assertEqual("Replay marker", self.window.table.item(0, 5).text())
        self.assertEqual("—", self.window.table.item(0, 6).text())
        # A marker's description repeats the marker/frame, so it is not evidence.
        self.assertEqual("—", self.window.table.item(0, 7).text())
        self.assertEqual("Pending", self.window.table.item(0, 8).text())
        self.assertEqual(event.event_id, self.window.table.item(0, 1).data(Qt.ItemDataRole.UserRole))
        self.assertEqual(9, self.window.table.columnCount())

    def test_user_facing_labels_use_canonical_domain_language(self):
        self.assertEqual("Find replay markers", self.window.scan_btn.text())
        self.assertEqual("Find candidates", self.window.hints_btn.text())
        self.assertEqual("Record selected native clips", self.window.record_btn.text())

        label_texts = [label.text() for label in self.window.findChildren(QLabel)]
        title_labels = [text for text in label_texts if "Video title" in text or "Event name" in text]
        self.assertEqual(["Video title"], title_labels)

        self.assertEqual("Spin", self.window.chk_spin.text())
        self.assertEqual("Off-track", self.window.chk_offtrack.text())
        self.assertEqual("Near-miss candidate", self.window.chk_nearmiss.text())
        self.assertEqual("Player incident count", self.window.chk_player_incident.text())

    def test_hide_excluded_control_describes_the_visibility_contract(self):
        hide = self.window.findChild(QCheckBox, "hideExcludedToggle")
        self.assertEqual("Hide excluded", hide.text())
        self.assertIn("without changing Include", hide.toolTip())
        self.assertNotIn("not included", hide.toolTip().casefold())

    def test_removed_possible_crash_controls_are_absent(self):
        window = self.window
        # The deleted controls leave no Python-facing object names behind.
        self.assertFalse(hasattr(window, "chk_crash"))
        self.assertFalse(hasattr(window, "threshold_crash"))
        self.assertNotIn("crash", window.filter_checkboxes)

        checkbox_labels = [box.text() for box in window.findChildren(QCheckBox)]
        label_texts = [label.text() for label in window.findChildren(QLabel)]
        self.assertNotIn("Possible crash", checkbox_labels)
        self.assertFalse(any("Possible crash" in text for text in label_texts))
        self.assertFalse(any("peak" in text.casefold() for text in label_texts))
        self.assertEqual(
            {"player_incident", "offtrack", "spin", "near_miss"},
            set(window._settings_from_ui().candidate_thresholds),
        )
        self.assertEqual(
            {"race_start", "replay_marker", "player_incident", "spin",
             "offtrack", "near_miss"},
            set(window._settings_from_ui().filters),
        )

    def test_review_toolbar_hosts_live_count_and_event_types_drawer(self):
        window = self.window
        toolbar = window.findChild(QWidget, "reviewToolbar")
        self.assertIsNotNone(toolbar)
        self.assertIsInstance(toolbar.layout(), QGridLayout)

        count = window.findChild(QLabel, "filterCount")
        self.assertIsNotNone(count)
        self.assertIs(count.parent(), toolbar)
        self.assertFalse(count.isHidden())
        self.assertIn("font-weight: bold", count.styleSheet())
        self.assertEqual("0 of 0 Events included", count.text())

        event_toggle = window.findChild(QToolButton, "eventTypesToggle")
        event_panel = window.findChild(QWidget, "eventTypesPanel")
        drivers_toggle = window.findChild(QToolButton, "driversToggle")
        drivers_panel = window.findChild(QWidget, "driversPanel")
        hide_toggle = window.findChild(QCheckBox, "hideExcludedToggle")
        for widget in (event_toggle, event_panel, drivers_toggle, drivers_panel, hide_toggle):
            self.assertIsNotNone(widget)
        self.assertIn("Event types", event_toggle.text())
        self.assertFalse(event_toggle.isChecked())
        self.assertEqual(Qt.ArrowType.RightArrow, event_toggle.arrowType())
        self.assertTrue(event_panel.isHidden())
        self.assertIn("Drivers", drivers_toggle.text())
        self.assertIn("0 of 0 included", drivers_toggle.text())
        self.assertEqual(Qt.ArrowType.RightArrow, drivers_toggle.arrowType())
        self.assertTrue(drivers_panel.isHidden())
        self.assertEqual("Hide excluded", hide_toggle.text())
        self.assertFalse(hide_toggle.isChecked())

        filters = window.findChild(QGroupBox, "reviewFilters")
        self.assertIsNotNone(filters)
        self.assertEqual("Review filters — included Event types", filters.title())
        self.assertIn(filters, event_panel.findChildren(QGroupBox))
        self.assertNotIn(filters, toolbar.findChildren(QWidget))
        _, root_widgets = self._root_layout_and_widgets(window)
        self.assertLess(root_widgets.index(toolbar), root_widgets.index(event_panel))
        self.assertLess(root_widgets.index(event_panel), root_widgets.index(window.table))
        grid_host = window.findChild(QWidget, "settingsGrid")
        self.assertNotIn(filters, grid_host.findChildren(QWidget))

        note_text = (
            "Applies to Events already in the review table · changes Include, "
            "not candidate discovery."
        )
        notes = [label for label in window.findChildren(QLabel) if label.text() == note_text]
        self.assertEqual(1, len(notes))
        self.assertIs(notes[0].parent(), filters)
        self.assertFalse(notes[0].isHidden())

        labels = [checkbox.text() for checkbox in window.filter_checkboxes.values()]
        self.assertEqual(
            [
                "Race start", "Replay markers", "Player incident count",
                "Spin", "Off-track", "Near-miss candidate",
            ],
            labels,
        )
        self.assertNotIn("Possible crash", labels)

        # No legacy Event sources wording remains anywhere visible.
        self.assertFalse(
            any("Event sources" in box.title() for box in window.findChildren(QGroupBox))
        )
        self.assertFalse(
            any("Event sources" in label.text() for label in window.findChildren(QLabel))
        )

    def test_toolbar_wraps_without_overflow_and_controls_are_keyboard_reachable(self):
        window = self.window
        toolbar = window.findChild(QWidget, "reviewToolbar")
        count = window.findChild(QLabel, "filterCount")
        autoscroll = window.findChild(QCheckBox, "autoscrollToggle")
        controls = (
            window.findChild(QToolButton, "eventTypesToggle"),
            window.findChild(QToolButton, "driversToggle"),
            window.findChild(QCheckBox, "hideExcludedToggle"),
        )
        for control in (*controls, autoscroll):
            self.assertNotEqual(Qt.FocusPolicy.NoFocus, control.focusPolicy())
            self.assertTrue(control.isEnabled())

        for width, height in ((1600, 1000), (1240, 860), (1024, 768)):
            with self.subTest(size=f"{width}x{height}"):
                window.resize(width, height)
                window.show()
                self.app.processEvents()
                self.app.processEvents()

                self.assertLessEqual(toolbar.minimumSizeHint().width(), toolbar.width())
                for control in (*controls, autoscroll, count):
                    self.assertFalse(control.isHidden())
                    self.assertGreater(control.width(), 0)
                    self.assertGreater(control.height(), 0)
                    self.assertGreaterEqual(control.x(), 0)
                    self.assertLessEqual(control.x() + control.width(), toolbar.width())
                    self.assertGreaterEqual(control.y(), 0)
                    self.assertLessEqual(control.y() + control.height(), toolbar.height())
                # The count sits on its own row, so the controls wrap instead of
                # competing for one overflowing horizontal strip.
                self.assertLess(count.y() + count.height(), controls[0].y())

    def test_toolbar_drawers_and_hide_excluded_state_round_trip(self):
        window = self.window
        event_toggle = window.findChild(QToolButton, "eventTypesToggle")
        drivers_toggle = window.findChild(QToolButton, "driversToggle")
        hide_toggle = window.findChild(QCheckBox, "hideExcludedToggle")

        event_toggle.click()
        drivers_toggle.click()
        hide_toggle.setChecked(True)
        loaded = window.settings_store.load()
        self.assertTrue(loaded.event_types_expanded)
        self.assertTrue(loaded.drivers_expanded)
        self.assertTrue(loaded.hide_excluded)

        # An ordinary autosave still carries all three view-state values.
        window.intro_seconds.setValue(9.0)
        loaded = window.settings_store.load()
        self.assertEqual(9.0, loaded.intro_seconds)
        self.assertTrue(loaded.event_types_expanded)
        self.assertTrue(loaded.drivers_expanded)
        self.assertTrue(loaded.hide_excluded)

        with patch.object(main_window_module.QTimer, "singleShot"):
            reopened = MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.findChild(QToolButton, "eventTypesToggle").isChecked())
        self.assertFalse(reopened.findChild(QWidget, "eventTypesPanel").isHidden())
        self.assertTrue(reopened.findChild(QToolButton, "driversToggle").isChecked())
        self.assertFalse(reopened.findChild(QWidget, "driversPanel").isHidden())
        self.assertTrue(reopened.findChild(QCheckBox, "hideExcludedToggle").isChecked())

        # Drawer state is view state: it persists during a Recording run without
        # carrying a programmatic edit to a locked setting.
        saved_pre = window.settings_store.load().pre_roll
        window._begin_activity("record")
        try:
            self.assertTrue(all(toggle.isEnabled() for toggle in (event_toggle, drivers_toggle)))
            window.pre.setValue(11.0)
            event_toggle.click()
            drivers_toggle.click()
            loaded = window.settings_store.load()
            self.assertFalse(loaded.event_types_expanded)
            self.assertFalse(loaded.drivers_expanded)
            self.assertEqual(saved_pre, loaded.pre_roll)
        finally:
            window._finish_activity("record")

    def test_event_type_options_follow_the_discovery_source_list(self):
        window = self.window
        panel = window.findChild(QWidget, "eventTypesPanel")
        self.assertEqual(
            [
                "Race start", "Replay markers", "Player incident count",
                "Spin", "Off-track", "Near-miss candidate",
            ],
            [checkbox.text() for checkbox in window.filter_checkboxes.values()],
        )
        self.assertEqual(
            {key for key, _label in settings_module.event_type_options()},
            set(window.filter_checkboxes),
        )

        # Removing a kind from the discovery thresholds removes its filter
        # option too; no stale checkbox is left in the drawer.
        reduced = {
            key: value for key, value in settings_module.DEFAULT_CANDIDATE_THRESHOLDS.items()
            if key != "spin"
        }
        with patch.dict(settings_module.DEFAULT_CANDIDATE_THRESHOLDS, reduced, clear=True):
            with patch.object(main_window_module.QTimer, "singleShot"):
                reopened = MainWindow()
            self.addCleanup(reopened.deleteLater)
            self.addCleanup(reopened.close)
            labels = [checkbox.text() for checkbox in reopened.filter_checkboxes.values()]
            self.assertNotIn("Spin", labels)
            self.assertNotIn("spin", reopened.filter_checkboxes)
            self.assertNotIn("spin", reopened._settings_from_ui().filters)

    def test_excluded_rows_are_dimmed_but_still_visible(self):
        window = self.window
        included = self._marker(frame=600, time=10.0)
        excluded = self._hint(
            kind="Spin", frame=660, time=11.0, car_idx=4, driver_name="Bob"
        )
        excluded.include = False
        window._add_event(included)
        window._add_event(excluded)

        included_row = window._row_by_event_id[included.event_id]
        excluded_row = window._row_by_event_id[excluded.event_id]
        self.assertEqual(2, window.table.rowCount())
        self.assertFalse(window.table.isRowHidden(excluded_row))
        self.assertEqual("1 of 2 Events included", window.filter_count.text())

        included_checkbox = window.table.cellWidget(included_row, 0)
        excluded_checkbox = window.table.cellWidget(excluded_row, 0)
        self.assertFalse(bool(included_checkbox.property("excluded")))
        self.assertEqual("", included_checkbox.styleSheet())
        self.assertTrue(excluded_checkbox.property("excluded"))
        self.assertTrue(excluded_checkbox.styleSheet().strip())

        # Every cell is dimmed, not just the Include cell.
        dim_color = window.table.item(excluded_row, 3).foreground().color()
        self.assertNotEqual(
            window.table.item(included_row, 3).foreground().color(), dim_color
        )
        for column in range(1, window.table.columnCount()):
            cell = window.table.item(excluded_row, column)
            self.assertIsNotNone(cell)
            self.assertEqual(dim_color, cell.foreground().color())

        excluded_checkbox.setChecked(True)
        self.assertTrue(excluded.include)
        self.assertFalse(bool(excluded_checkbox.property("excluded")))
        self.assertEqual("", excluded_checkbox.styleSheet())
        self.assertNotEqual(
            dim_color, window.table.item(excluded_row, 3).foreground().color()
        )
        self.assertEqual("2 of 2 Events included", window.filter_count.text())

        window.chk_spin.setChecked(False)
        self.assertTrue(excluded_checkbox.property("excluded"))
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertEqual(2, window.table.rowCount())

        # A table rebuild keeps the dim state without dropping the row.
        window._rebuild_event_table()
        rebuilt_row = window._row_by_event_id[excluded.event_id]
        self.assertFalse(window.table.isRowHidden(rebuilt_row))
        self.assertTrue(window.table.cellWidget(rebuilt_row, 0).property("excluded"))
        self.assertEqual(2, window.table.rowCount())

        window.chk_spin.setChecked(True)
        self.assertFalse(
            bool(window.table.cellWidget(rebuilt_row, 0).property("excluded"))
        )

    def test_hide_excluded_hides_only_excluded_rows_and_restores_them(self):
        window = self.window
        window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"}
            ],
        })
        included = self._marker(frame=600, time=10.0)
        excluded = self._hint(
            kind="Spin", frame=660, time=11.0, car_idx=4, driver_name="Bob"
        )
        excluded.include = False
        window._add_event(included)
        window._add_event(excluded)
        included_row = window._row_by_event_id[included.event_id]
        excluded_row = window._row_by_event_id[excluded.event_id]
        hide = window.findChild(QCheckBox, "hideExcludedToggle")
        events = (included, excluded)
        snapshot = {event.event_id: event.to_dict() for event in events}

        # Every Event is listed by default; the excluded one is merely dimmed.
        self.assertFalse(hide.isChecked())
        self.assertFalse(window.table.isRowHidden(excluded_row))
        self.assertFalse(window.table.isRowHidden(included_row))
        self.assertTrue(window.table.cellWidget(excluded_row, 0).property("excluded"))
        self.assertEqual("1 of 2 Events included", window.filter_count.text())

        hide.setChecked(True)
        self.assertTrue(window.table.isRowHidden(excluded_row))
        self.assertFalse(window.table.isRowHidden(included_row))
        self.assertEqual(2, window.table.rowCount())
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertTrue(window.record_btn.isEnabled())
        self.assertTrue(window.table.cellWidget(excluded_row, 0).property("excluded"))
        self.assertEqual(snapshot, {event.event_id: event.to_dict() for event in events})

        hide.setChecked(False)
        self.assertFalse(window.table.isRowHidden(excluded_row))
        self.assertFalse(window.table.isRowHidden(included_row))
        self.assertEqual(2, window.table.rowCount())
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertTrue(window.record_btn.isEnabled())
        self.assertEqual(snapshot, {event.event_id: event.to_dict() for event in events})

    def test_hide_excluded_follows_include_edits_filters_and_new_events(self):
        window = self.window
        hide = window.findChild(QCheckBox, "hideExcludedToggle")
        marker = self._marker(frame=600, time=10.0)
        spin = self._hint(
            kind="Spin", frame=660, time=11.0, car_idx=4, driver_name="Bob"
        )
        window._add_event(marker)
        window._add_event(spin)
        hide.setChecked(True)
        spin_row = window._row_by_event_id[spin.event_id]

        # A manual Include edit changes visibility without touching the row.
        window.table.cellWidget(spin_row, 0).setChecked(False)
        self.assertTrue(window.table.isRowHidden(spin_row))
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        window.table.cellWidget(spin_row, 0).setChecked(True)
        self.assertFalse(window.table.isRowHidden(spin_row))
        self.assertEqual("2 of 2 Events included", window.filter_count.text())

        # Retroactive filter changes and later Events follow the same rule.
        window.chk_spin.setChecked(False)
        self.assertTrue(window.table.isRowHidden(spin_row))
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        later = self._hint(
            kind="Spin", frame=720, time=12.0, car_idx=5, driver_name="Dana"
        )
        window._add_event(later)
        later_row = window._row_by_event_id[later.event_id]
        self.assertTrue(window.table.isRowHidden(later_row))
        self.assertFalse(window.table.isRowHidden(window._row_by_event_id[marker.event_id]))
        self.assertEqual("1 of 3 Events included", window.filter_count.text())
        self.assertEqual(3, window.table.rowCount())

        window.chk_spin.setChecked(True)
        self.assertFalse(window.table.isRowHidden(spin_row))
        self.assertFalse(window.table.isRowHidden(later_row))
        self.assertEqual("3 of 3 Events included", window.filter_count.text())

        # A rebuild keeps both the rows and their visibility in step.
        window.chk_spin.setChecked(False)
        window._rebuild_event_table()
        self.assertTrue(window.table.isRowHidden(window._row_by_event_id[spin.event_id]))
        self.assertTrue(window.table.isRowHidden(window._row_by_event_id[later.event_id]))
        self.assertFalse(window.table.isRowHidden(window._row_by_event_id[marker.event_id]))
        self.assertEqual("1 of 3 Events included", window.filter_count.text())

    def test_filter_count_tracks_row_edits_and_disables_record_at_zero(self):
        window = self.window
        window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"}
            ],
        })
        marker = self._marker(session_num=2)
        spin = self._hint(
            kind="Spin", frame=660, time=11.0, session_num=2,
            car_idx=4, driver_name="Bob",
        )
        window._add_event(marker)
        window._add_event(spin)
        self.assertEqual("2 of 2 Events included", window.filter_count.text())
        self.assertTrue(window.record_btn.isEnabled())

        marker_checkbox = window.table.cellWidget(
            window._row_by_event_id[marker.event_id], 0
        )
        marker_checkbox.setChecked(False)
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertTrue(window.record_btn.isEnabled())

        spin_checkbox = window.table.cellWidget(
            window._row_by_event_id[spin.event_id], 0
        )
        spin_checkbox.setChecked(False)
        self.assertEqual("0 of 2 Events included", window.filter_count.text())
        self.assertFalse(window.record_btn.isEnabled())

        window.chk_spin.setChecked(False)
        window.chk_spin.setChecked(True)  # a real toggle re-includes the Spin Event
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertTrue(window.record_btn.isEnabled())

        marker_checkbox.setChecked(True)
        window.chk_marker.setChecked(False)
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        window.chk_spin.setChecked(False)
        self.assertEqual("0 of 2 Events included", window.filter_count.text())
        self.assertFalse(window.record_btn.isEnabled())

    def test_filter_toggle_retroactively_sets_include_on_existing_events(self):
        window = self.window
        marker = self._marker()
        spin = self._hint(
            kind="Spin", frame=660, time=11.0, car_idx=4, driver_name="Bob"
        )
        window._add_event(marker)
        window._add_event(spin)
        marker_row = window._row_by_event_id[marker.event_id]
        spin_row = window._row_by_event_id[spin.event_id]
        self.assertEqual("2 of 2 Events included", window.filter_count.text())

        window.chk_spin.setChecked(False)
        self.assertFalse(spin.include)
        self.assertFalse(window.table.cellWidget(spin_row, 0).isChecked())
        self.assertTrue(marker.include)  # a different filter is untouched
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertEqual(2, window.table.rowCount())  # no row is hidden

        window.chk_spin.setChecked(True)
        self.assertTrue(spin.include)
        self.assertTrue(window.table.cellWidget(spin_row, 0).isChecked())
        self.assertEqual("2 of 2 Events included", window.filter_count.text())

        window.chk_marker.setChecked(False)
        self.assertFalse(marker.include)
        self.assertFalse(window.table.cellWidget(marker_row, 0).isChecked())
        self.assertTrue(spin.include)
        self.assertEqual("1 of 2 Events included", window.filter_count.text())
        self.assertEqual(2, window.table.rowCount())
        self.assertFalse(window.settings_store.load().filters["replay_marker"])

    def test_filter_toggle_sets_default_for_later_matching_events(self):
        window = self.window
        window.chk_spin.setChecked(False)
        earlier = self._hint(
            kind="Spin", frame=660, time=11.0, car_idx=4, driver_name="Bob"
        )
        window._add_event(earlier)
        self.assertFalse(earlier.include)
        self.assertFalse(window.table.cellWidget(0, 0).isChecked())
        self.assertEqual("0 of 1 Events included", window.filter_count.text())

        window.chk_spin.setChecked(True)
        self.assertTrue(earlier.include)  # the existing Event follows the toggle
        later = self._hint(
            kind="Spin", frame=720, time=12.0, car_idx=5, driver_name="Dana"
        )
        window._add_event(later)
        self.assertTrue(later.include)  # later matching Events inherit the default
        self.assertEqual(2, window.table.rowCount())
        self.assertEqual("2 of 2 Events included", window.filter_count.text())

    def test_review_filters_do_not_change_candidate_discovery(self):
        window = self.window
        window.detector.feed(self._telemetry())
        window.detector.feed(self._candidate_sample())
        first_kinds = sorted(event.kind for event in window.detector.events)
        first_count = len(first_kinds)
        self.assertGreater(first_count, 0)

        for checkbox in window.filter_checkboxes.values():
            checkbox.setChecked(not checkbox.isChecked())
            checkbox.setChecked(not checkbox.isChecked())

        later_sample = self._telemetry(
            replay_time=200.0,
            frame=8000,
            frame_end=8000,
            yaw_rate=1.4,
            car_track_surfaces=[
                SURFACE_ON_TRACK, SURFACE_ON_TRACK,
                SURFACE_OFF_TRACK, SURFACE_ON_TRACK,
            ],
            car_lap_dist_pct=[0.5, 0.5001, 0.6, 0.7],
        )
        window.detector.feed(self._telemetry(replay_time=199.0, frame=7900, frame_end=7900))
        window.detector.feed(later_sample)
        new_events = window.detector.events[first_count:]
        self.assertEqual(first_kinds, sorted(event.kind for event in new_events))

    def test_auto_shot_checkbox_names_only_the_auto_shot_bit(self):
        checkbox = self.window.auto_camera

        self.assertEqual("Use iRacing Incident auto-shot", checkbox.text())
        tooltip = checkbox.toolTip()
        self.assertIn("Incident auto-shot", tooltip)
        self.assertIn("car", tooltip.lower())
        self.assertIn("camera group", tooltip.lower())

    def test_overlay_checkbox_and_native_only_diagnostic_label_are_clear(self):
        checkbox = self.window.overlay_enabled
        self.assertIn("Final video", checkbox.text())
        self.assertIn("Overlays", checkbox.text())
        self.assertIn("Native-only mode (diagnostic)", checkbox.toolTip())

        notes = [
            label for label in self.window.findChildren(QLabel)
            if "Native-only mode (diagnostic)" in label.text()
        ]
        self.assertEqual(1, len(notes))
        note = notes[0]
        self.assertFalse(note.isHidden())
        self.assertIn("Native clips", note.text())
        self.assertIn("Combined video", note.text())
        self.assertIn("no Final video", note.text())
        self.assertIn("Native-only mode (diagnostic)", note.toolTip())

    def test_drivers_cell_seeds_names_and_is_the_only_editable_cell(self):
        event = self._marker(driver_names=["Alice", "Bob"], driver_name="Alice", car_idx_b=4)
        self.window._driver_names = {4: "Carol"}
        self.window._add_event(event)

        cell = self.window.table.item(0, 3)
        self.assertEqual("Alice, Bob, Carol", cell.text())
        self.assertTrue(cell.flags() & Qt.ItemFlag.ItemIsEditable)
        for column in (1, 2, 4, 5, 6, 7, 8):
            self.assertFalse(
                self.window.table.item(0, column).flags() & Qt.ItemFlag.ItemIsEditable,
                f"column {column} must stay read-only",
            )

    def test_editing_drivers_cell_persists_without_changing_other_columns(self):
        event = self._marker(driver_name="Alice")
        self.window._add_event(event)

        cell = self.window.table.item(0, 3)
        cell.setText("Alice, Carol")
        self.assertEqual(["Alice", "Carol"], event.driver_names)
        self.assertEqual("Alice", event.driver_name)  # camera driver stays intact
        self.assertEqual("Replay incident marker", self.window.table.item(0, 4).text())
        self.assertEqual("Pending", self.window.table.item(0, 8).text())

        cell.setText("")
        self.assertEqual([], event.driver_names)
        self.assertTrue(event.drivers_edited)

    def test_cleared_drivers_cell_is_not_reseeded(self):
        event = self._marker(car_idx=3, driver_name="Alice", car_idx_b=4)
        self.window._driver_names = {3: "Alice", 4: "Carol"}
        self.window._add_event(event)
        cell = self.window.table.item(0, 3)
        self.assertEqual("Alice, Carol", cell.text())

        cell.setText("")
        self.window._refresh_event_row(event)

        self.assertEqual([], event.driver_names)
        self.assertTrue(event.drivers_edited)
        self.assertEqual("", self.window.table.item(0, 3).text())

    def test_refreshing_status_does_not_overwrite_drivers(self):
        event = self._marker(driver_names=["Alice", "Bob"])
        self.window._add_event(event)

        event.recording_status = "Recorded"
        self.window._refresh_event_row(event)

        self.assertEqual("Alice, Bob", self.window.table.item(0, 3).text())
        self.assertEqual("Recorded", self.window.table.item(0, 8).text())

    def test_event_done_updates_each_event_status_independently_of_run_failure(self):
        recorded = self._marker(driver_names=["Alice", "Bob"], frame=600)
        failed = self._hint(frame=1_200, time=20.0, car_idx=4, driver_name="Bob")
        self.window._add_event(recorded)
        self.window._add_event(failed)
        recorded_row = self.window._row_by_event_id[recorded.event_id]
        failed_row = self.window._row_by_event_id[failed.event_id]
        drivers = [
            self.window.table.item(recorded_row, 3).text(),
            self.window.table.item(failed_row, 3).text(),
        ]

        class FakeRecorder:
            """Recorder double whose event_done signal can be driven by the test."""

            def __init__(self, *args, **kwargs):
                self.status = _GuiSignal()
                self.progress = _GuiSignal()
                self.event_done = _GuiSignal()
                self.error = _GuiSignal()
                self.done = _GuiSignal()
                self.cancelled = _GuiSignal()
                self.finished = _GuiSignal()

            def start(self):
                return None

            def stop(self):
                return None

            def isRunning(self):
                return False

        self.window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", FakeRecorder):
            self.window._start_recording()
        try:
            recorder = self.window.recorder
            recorded.recording_status = "Recorded"
            recorder.event_done.emit(recorded)
            failed.recording_status = "Failed"
            recorder.event_done.emit(failed)
            self.window._record_status(
                "Overlay presentation failed; no Final video was created."
            )

            self.assertEqual("Recorded", self.window.table.item(recorded_row, 8).text())
            self.assertEqual("Failed", self.window.table.item(failed_row, 8).text())
            self.assertEqual(
                "Recording failed • no Final video", self.window.connection_status.text()
            )
            self.assertEqual(drivers, [
                self.window.table.item(recorded_row, 3).text(),
                self.window.table.item(failed_row, 3).text(),
            ])
        finally:
            self.window._finish_activity("record")

    def test_blank_driver_names_show_an_empty_editable_cell(self):
        self.window._add_event(self._marker(driver_name=""))
        self.assertEqual("", self.window.table.item(0, 3).text())

    def test_overlay_settings_round_trip_through_widgets(self):
        settings = AppSettings(
            event_name="Season 4 Final",
            overlay_enabled=False,
            intro_seconds=7.5,
            broll_enabled=True,
            broll_camera_group=3,
            broll_camera_index=2,
            broll_start_frame=120,
            broll_seconds=9.0,
            broll_time_offset=-1.25,
            leaderboard_enabled=False,
            leaderboard_rows=8,
            overlay_font_family="Segoe UI",
            overlay_fonts_dir="C:/Windows/Fonts",
            overlay_time_offset=0.5,
            overlay_width=1920,
            overlay_height=1080,
            overlay_fps=60,
        )
        self.window._apply_settings(settings)

        loaded = self.window._settings_from_ui()

        for name in (
            "event_name",
            "overlay_enabled",
            "intro_seconds",
            "broll_enabled",
            "broll_camera_group",
            "broll_camera_index",
            "broll_start_frame",
            "broll_seconds",
            "broll_time_offset",
            "leaderboard_enabled",
            "leaderboard_rows",
            "overlay_font_family",
            "overlay_fonts_dir",
            "overlay_time_offset",
            "overlay_width",
            "overlay_height",
            "overlay_fps",
        ):
            with self.subTest(setting=name):
                self.assertEqual(getattr(settings, name), getattr(loaded, name))

    def test_same_uuid_is_never_added_twice(self):
        marker = self._marker()

        self.window._add_event(marker)
        self.window._add_event(marker)

        self.assertEqual(1, self.window.table.rowCount())
        self.assertIs(marker, self.window.incidents[0])

    def test_telemetry_hints_same_known_car_and_new_uuids_collapse(self):
        first = self._hint()
        duplicate = replace(first, event_id="another-uuid")

        self.window._add_event(first)
        self.window._add_event(duplicate)

        self.assertEqual(1, self.window.table.rowCount())
        self.assertEqual(1, len(self.window.incidents))
        self.assertIs(first, self.window.incidents[0])
        self.assertIn("Skipped duplicate event", self.window.log.toPlainText())

    def test_two_official_markers_close_together_are_both_kept(self):
        first = self._marker(frame=600, time=10.0)
        # 30 frames / 0.5 s later, same car: an official marker is never
        # collapsed into another official marker.
        second = self._marker(frame=630, time=10.5)

        self.window._add_event(first)
        self.window._add_event(second)

        self.assertEqual(2, self.window.table.rowCount())
        self.assertEqual([600, 630], [event.frame for event in self.window.incidents])
        self.assertTrue(all(event.source == "iRacing replay marker"
                            for event in self.window.incidents))
        self.assertNotIn("Skipped duplicate event", self.window.log.toPlainText())

    def test_status_column_is_color_coded(self):
        event = self._hint(frame=100, car_idx=1)
        self.window._add_event(event)

        # Pending default
        self.assertEqual("#61afef", self.window.table.item(0, 8).foreground().color().name())

        event.recording_status = "Recorded"
        self.window._refresh_event_row(event)
        self.assertEqual("#98c379", self.window.table.item(0, 8).foreground().color().name())

        event.recording_status = "Failed"
        self.window._refresh_event_row(event)
        self.assertEqual("#e06c75", self.window.table.item(0, 8).foreground().color().name())

    def test_severity_column_is_color_coded(self):
        self.window._add_event(self._hint(kind="Spin", severity="High", frame=100, car_idx=1))
        self.window._add_event(self._hint(kind="Spin", severity="Medium", frame=1000, car_idx=2))
        self.window._add_event(self._hint(kind="Off-track", severity="Low", frame=2000, car_idx=3))

        high = self.window.table.item(0, 6).foreground().color().name()
        medium = self.window.table.item(1, 6).foreground().color().name()
        low = self.window.table.item(2, 6).foreground().color().name()
        self.assertEqual("#e06c75", high)
        self.assertEqual("#e5c07b", medium)
        self.assertEqual("#61afef", low)

    def test_status_color_branches(self):
        cases = [
            ("Recorded", "#98c379"),
            ("Recorded (partial)", "#e5c07b"),
            ("No native file detected", "#e5c07b"),
            ("Failed", "#e06c75"),
            ("Cancelled", "#e06c75"),
            ("Stopped", "#e06c75"),
            ("Recording", "#61afef"),
            ("Pending", "#61afef"),
            ("Unknown status", None),
            ("", None),
            (None, None),
        ]
        for status, expected in cases:
            with self.subTest(status=status):
                color = MainWindow._status_color(status)
                if expected is None:
                    self.assertIsNone(color)
                else:
                    self.assertEqual(QColor(expected), color)

        event = self._marker(frame=100, car_idx=1)
        self.window._add_event(event)
        for status in ("Recorded (partial)", "No native file detected", "Unknown status"):
            with self.subTest(status=status):
                event.recording_status = status
                self.window._refresh_event_row(event)
                self.assertEqual(status, self.window.table.item(0, 8).text())

    def test_severity_color_unknowns_have_no_override(self):
        cases = [
            ("Official", "#e06c75"),
            ("High", "#e06c75"),
            ("Medium", "#e5c07b"),
            ("Low", "#61afef"),
            ("Unknown", None),
            ("", None),
            (None, None),
        ]
        for severity, expected in cases:
            with self.subTest(severity=severity):
                color = MainWindow._severity_color(severity)
                if expected is None:
                    self.assertIsNone(color)
                else:
                    self.assertEqual(QColor(expected), color)

    def test_review_filter_toggle_retroactively_sets_existing_event_includes(self):
        event = self._marker()
        self.window._add_event(event)
        checkbox = self.window.table.cellWidget(0, 0)
        self.assertTrue(event.include)
        self.assertTrue(checkbox.isChecked())

        for checked in (False, True):
            with self.subTest(review_filter_checked=checked):
                self.window.chk_marker.setChecked(checked)
                # The existing Event follows the filter in both directions,
                # while its row stays visible.
                self.assertEqual(checked, event.include)
                self.assertEqual(checked, checkbox.isChecked())
                self.assertEqual(1, self.window.table.rowCount())
                self.assertFalse(self.window.table.isRowHidden(0))
                self.assertEqual(
                    checked, self.window.settings_store.load().filters["replay_marker"]
                )

        # The latest toggle also becomes the default for later matching Events.
        self.window.chk_marker.setChecked(False)
        later = self._marker(frame=700, time=12.0)
        self.window._add_event(later)
        self.assertFalse(later.include)
        self.assertEqual(2, self.window.table.rowCount())
        self.assertFalse(self.window.table.isRowHidden(1))

    def test_official_marker_and_nearby_hint_same_car_are_collapsed(self):
        marker = self._marker()
        hint = self._hint()

        self.window._add_event(marker)
        self.window._add_event(hint)

        self.assertEqual(1, self.window.table.rowCount())
        # The event already in the list (the official marker) wins.
        self.assertEqual("Replay incident marker", self.window.incidents[0].kind)
        self.assertEqual(3, self.window.incidents[0].car_idx)
        self.assertEqual("—", self.window.table.item(0, 7).text())
        self.assertIn("Skipped duplicate event", self.window.log.toPlainText())

    def test_unknown_car_hints_are_not_collapsed(self):
        first = self._hint(car_idx=None, driver_name="")
        second = self._hint(car_idx=None, driver_name="", frame=612)
        known = self._hint(car_idx=4, driver_name="Bob", frame=615)

        for event in (first, second, known):
            self.window._add_event(event)

        self.assertEqual(3, self.window.table.rowCount())
        self.assertEqual([None, None, 4], [event.car_idx for event in self.window.incidents])
        self.assertNotIn("Skipped duplicate event", self.window.log.toPlainText())

    def test_hint_with_unknown_car_does_not_collapse_an_official_marker(self):
        self.window._add_event(self._marker())
        self.window._add_event(self._hint(car_idx=None, driver_name=""))

        self.assertEqual(2, self.window.table.rowCount())
        self.assertEqual("iRacing replay marker", self.window.incidents[0].source)
        self.assertEqual("Player telemetry", self.window.incidents[1].source)

    def test_hints_for_different_known_cars_are_not_collapsed(self):
        self.window._add_event(self._hint(car_idx=3, driver_name="Alice"))
        self.window._add_event(self._hint(car_idx=4, driver_name="Bob"))

        self.assertEqual(2, self.window.table.rowCount())

    def test_race_start_filter_key_and_checkbox(self):
        event = Incident(
            time=1.0,
            frame=100,
            session_num=2,
            kind="Race start",
            severity="Info",
            description="Race start",
            source="Race start detector",
        )
        self.assertEqual("race_start", self.window._filter_key(event))
        self.window.chk_race_start.setChecked(False)
        self.window._add_event(event)
        self.assertEqual(1, self.window.table.rowCount())
        checkbox = self.window.table.cellWidget(0, 0)
        self.assertFalse(checkbox.isChecked())

    def test_race_start_not_collapsed_by_proximity(self):
        race_start = Incident(
            time=10.0,
            frame=600,
            session_num=0,
            car_idx=3,
            kind="Race start",
            severity="Info",
            description="Race start",
            source="Race start detector",
        )
        nearby_hint = self._hint()
        self.window._add_event(race_start)
        self.window._add_event(nearby_hint)
        self.assertEqual(2, self.window.table.rowCount())

    def test_race_start_added_after_hints_stays_in_replay_order(self):
        later_hint = self._hint(frame=1800, time=30.0, car_idx=4, driver_name="Bob")
        race_start = Incident(
            time=1.0,
            frame=60,
            session_num=0,
            car_idx=None,
            kind="Race start",
            severity="Info",
            description="Race start",
            source="Race start detector",
        )

        self.window._add_event(later_hint)
        self.window._add_event(race_start)

        self.assertEqual([60, 1800], [event.frame for event in self.window.incidents])
        self.assertEqual(
            race_start.event_id,
            self.window.table.item(0, 1).data(Qt.ItemDataRole.UserRole),
        )
        self.assertEqual(
            later_hint.event_id,
            self.window.table.item(1, 1).data(Qt.ItemDataRole.UserRole),
        )
        self.assertEqual(0, self.window._row_by_event_id[race_start.event_id])
        self.assertEqual(1, self.window._row_by_event_id[later_hint.event_id])

    def test_legacy_event_without_session_uses_time_fallback(self):
        early_marker = self._marker(frame=60, time=1.0)
        # Pre-frame events have no frame or session; 30 s * 60 fps = frame 1800.
        legacy_event = self._hint(
            time=30.0, frame=None, session_num=None, car_idx=4, driver_name="Bob"
        )

        self.window._add_event(legacy_event)
        self.window._add_event(early_marker)

        self.assertIs(early_marker, self.window.incidents[0])
        self.assertIs(legacy_event, self.window.incidents[1])

    def test_equal_positions_keep_discovery_order_and_shift_checkboxes(self):
        first = self._hint(frame=600, time=10.0, car_idx=4, driver_name="Bob")
        later = self._hint(frame=900, time=15.0, car_idx=5, driver_name="Carol")
        tied_marker = self._marker(frame=600, time=10.0, car_idx=6, driver_name="Dave")

        self.window._add_event(first)
        self.window._add_event(later)
        tied_marker.include = False
        self.window._add_event(tied_marker)

        # bisect_right places the tied marker after the existing frame-600 row.
        self.assertEqual([first, tied_marker, later], self.window.incidents)
        self.assertEqual(
            tied_marker.event_id,
            self.window.table.item(1, 1).data(Qt.ItemDataRole.UserRole),
        )
        self.assertFalse(self.window.table.cellWidget(1, 0).isChecked())
        self.assertTrue(self.window.table.cellWidget(2, 0).isChecked())
        self.assertEqual(1, self.window._row_by_event_id[tied_marker.event_id])
        self.assertEqual(2, self.window._row_by_event_id[later.event_id])

    def _show_scrollable_table(self, count=14):
        """Show the real table with enough Events to make scrolling possible."""

        for index in range(count):
            self.window._add_event(self._marker(
                frame=600 + index * 600,
                time=10.0 + index * 10.0,
                car_idx=3 + index,
                driver_name=f"Driver {index}",
            ))
        self.window.resize(1200, 600)
        self.window.show()
        self.app.processEvents()
        self.app.processEvents()
        scroll = self.window.table.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        return scroll

    def _event_row_is_visible(self, event):
        row = self.window._row_by_event_id[event.event_id]
        index = self.window.table.model().index(row, 1)
        rect = self.window.table.visualRect(index)
        return rect.intersects(self.window.table.viewport().rect())

    def _review_values(self, event):
        """Include and all review-owned cells that activity must not rewrite."""

        row = self.window._row_by_event_id[event.event_id]
        return (
            self.window.table.cellWidget(row, 0).isChecked(),
            tuple(
                self.window.table.item(row, column).text()
                for column in range(1, 8)
            ),
        )

    @staticmethod
    def _autoscroll_checkbox(window):
        """Find the labelled autoscroll control through the GUI seam."""

        matches = [
            checkbox for checkbox in window.findChildren(QCheckBox)
            if "autoscroll" in checkbox.text().casefold()
        ]
        if len(matches) != 1:
            raise AssertionError(
                f"expected one labelled autoscroll control, found {len(matches)}"
            )
        return matches[0]

    def test_autoscroll_new_replay_marker_at_start_of_sorted_table(self):
        scroll = self._show_scrollable_table()
        scroll.setValue(scroll.maximum())

        early = self._marker(frame=60, time=1.0, car_idx=50, driver_name="Early")
        self.window._add_event(early)

        self.assertEqual(0, self.window._row_by_event_id[early.event_id])
        self.assertTrue(self._event_row_is_visible(early))
        self.assertEqual(0, scroll.value())

    def test_autoscroll_new_event_in_middle_of_sorted_table(self):
        scroll = self._show_scrollable_table()
        scroll.setValue(scroll.maximum())

        middle = self._marker(frame=3_300, time=55.0, car_idx=50, driver_name="Middle")
        self.window._add_event(middle)

        row = self.window._row_by_event_id[middle.event_id]
        self.assertEqual(5, row)
        self.assertTrue(self._event_row_is_visible(middle))
        self.assertLess(scroll.value(), scroll.maximum())

    def test_autoscroll_new_event_at_end_of_sorted_table(self):
        scroll = self._show_scrollable_table()
        scroll.setValue(0)

        latest = self._marker(frame=9_000, time=150.0, car_idx=50, driver_name="Latest")
        self.window._add_event(latest)

        row = self.window._row_by_event_id[latest.event_id]
        self.assertEqual(self.window.table.rowCount() - 1, row)
        self.assertTrue(self._event_row_is_visible(latest))
        self.assertEqual(scroll.maximum(), scroll.value())

    def test_autoscroll_rapid_additions_end_on_most_recent_event(self):
        self._show_scrollable_table()
        scroll = self.window.table.verticalScrollBar()
        scroll.setValue(0)

        late = self._marker(frame=9_000, time=150.0, car_idx=50, driver_name="Late")
        early = self._marker(frame=60, time=1.0, car_idx=51, driver_name="Early")
        middle = self._marker(frame=3_300, time=55.0, car_idx=52, driver_name="Middle")
        for event in (late, early, middle):
            self.window._add_event(event)

        self.assertTrue(self._event_row_is_visible(middle))
        self.assertFalse(self._event_row_is_visible(early))
        self.assertFalse(self._event_row_is_visible(late))

    def test_autoscroll_follows_each_discovery_kind(self):
        self._show_scrollable_table()
        race_start = Incident(
            time=55.0,
            frame=3_300,
            session_num=0,
            car_idx=None,
            kind="Race start",
            severity="Info",
            description="Race start",
            source="Race start detector",
        )
        kinds = [
            self._marker(frame=3_300, time=55.0, car_idx=50, driver_name="Marker"),
            self._hint(frame=3_300, time=55.0, car_idx=51, driver_name="Candidate"),
            race_start,
        ]
        scroll = self.window.table.verticalScrollBar()

        for event in kinds:
            with self.subTest(kind=event.kind):
                scroll.setValue(0)
                self.window._add_event(event)
                self.assertTrue(self._event_row_is_visible(event))

    def test_autoscroll_rapid_status_updates_end_on_most_recent_event(self):
        scroll = self._show_scrollable_table()
        events = list(self.window.incidents)
        first, middle, latest = events[1], events[7], events[-2]
        # A reviewer-owned Include choice and driver edit must survive scrolling.
        self.window.table.cellWidget(self.window._row_by_event_id[first.event_id], 0).setChecked(False)
        self.window.table.item(self.window._row_by_event_id[first.event_id], 3).setText("Edited driver")
        before = {event.event_id: self._review_values(event) for event in (first, middle, latest)}
        scroll.setValue(0)

        self.window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", _FakeRecorder):
            self.window._start_recording()
        try:
            recorder = self.window.recorder
            for event, status in (
                (first, "Recorded"),
                (middle, "Recorded (partial)"),
                (latest, "No native file detected"),
            ):
                event.recording_status = status
                recorder.event_done.emit(event)

            self.assertTrue(self._event_row_is_visible(latest))
            self.assertFalse(self._event_row_is_visible(first))
            for event in (first, middle, latest):
                with self.subTest(event=event.event_id):
                    self.assertEqual(before[event.event_id], self._review_values(event))
            self.assertEqual("Recorded", self.window.table.item(
                self.window._row_by_event_id[first.event_id], 8).text())
            self.assertEqual("Recorded (partial)", self.window.table.item(
                self.window._row_by_event_id[middle.event_id], 8).text())
            self.assertEqual("No native file detected", self.window.table.item(
                self.window._row_by_event_id[latest.event_id], 8).text())
        finally:
            self.window._finish_activity("record")

    def test_autoscroll_later_activity_wins_between_additions_and_status_updates(self):
        self._show_scrollable_table()
        events = list(self.window.incidents)
        updated = events[2]
        scroll = self.window.table.verticalScrollBar()

        self.window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", _FakeRecorder):
            self.window._start_recording()
        try:
            recorder = self.window.recorder
            added = self._marker(frame=9_000, time=150.0, car_idx=50, driver_name="Later add")
            self.window._add_event(added)
            self.assertTrue(self._event_row_is_visible(added))

            updated.recording_status = "Stopped"
            recorder.event_done.emit(updated)
            self.assertTrue(self._event_row_is_visible(updated))
            self.assertFalse(self._event_row_is_visible(added))
        finally:
            self.window._finish_activity("record")

    def test_disabling_autoscroll_leaves_scroll_position_on_addition_and_status_change(self):
        scroll = self._show_scrollable_table()
        self._autoscroll_checkbox(self.window).setChecked(False)
        events = list(self.window.incidents)
        updated = events[7]
        scroll.setValue(scroll.maximum() // 2)
        position = scroll.value()

        added = self._marker(frame=3_300, time=55.0, car_idx=50, driver_name="No follow")
        self.window._add_event(added)
        self.assertEqual(position, scroll.value())

        self.window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", _FakeRecorder):
            self.window._start_recording()
        try:
            updated.recording_status = "Recorded"
            self.window.recorder.event_done.emit(updated)
            self.assertEqual(position, scroll.value())
        finally:
            self.window._finish_activity("record")

    def test_autoscroll_control_is_visible_in_toolbar_with_drawer_collapsed(self):
        window = self.window
        checkbox = self._autoscroll_checkbox(window)
        self.assertTrue(checkbox.isChecked())
        self.assertEqual("Autoscroll to latest Event", checkbox.text())
        self.assertEqual("autoscrollToggle", checkbox.objectName())

        toolbar = window.findChild(QWidget, "reviewToolbar")
        panel = window.findChild(QWidget, "eventTypesPanel")
        self.assertIn(checkbox, toolbar.findChildren(QCheckBox))
        review_groups = [
            group for group in window.findChildren(QGroupBox)
            if group.objectName() == "reviewFilters"
        ]
        self.assertEqual(1, len(review_groups))
        self.assertNotIn(checkbox, review_groups[0].findChildren(QCheckBox))

        window.show()
        self.app.processEvents()
        self.assertTrue(panel.isHidden())
        self.assertTrue(checkbox.isVisible())

    def test_enabled_autoscroll_follows_addition_and_status_change(self):
        scroll = self._show_scrollable_table()
        self._autoscroll_checkbox(self.window).setChecked(True)
        scroll.setValue(scroll.maximum())

        added = self._marker(frame=3_300, time=55.0, car_idx=50, driver_name="Follow add")
        self.window._add_event(added)
        self.assertTrue(self._event_row_is_visible(added))

        updated = self.window.incidents[1]
        scroll.setValue(scroll.maximum())
        self.assertFalse(self._event_row_is_visible(updated))
        self.window._iracing_ready = True
        with patch.object(main_window_module, "NativeRecorder", _FakeRecorder):
            self.window._start_recording()
        try:
            updated.recording_status = "Recorded"
            self.window.recorder.event_done.emit(updated)
            self.assertTrue(self._event_row_is_visible(updated))
        finally:
            self.window._finish_activity("record")

    def test_hide_excluded_keeps_autoscroll_off_hidden_rows(self):
        scroll = self._show_scrollable_table()
        hide = self.window.findChild(QCheckBox, "hideExcludedToggle")
        hide.setChecked(True)
        updated = self.window.incidents[7]
        updated_row = self.window._row_by_event_id[updated.event_id]
        self.window.table.cellWidget(updated_row, 0).setChecked(False)
        self.assertTrue(self.window.table.isRowHidden(updated_row))
        scroll.setValue(scroll.maximum() // 2)
        position = scroll.value()

        scroll_calls = []
        original_scroll = self.window.table.scrollToItem

        def record_scroll(item, hint):
            scroll_calls.append(item.row())
            return original_scroll(item, hint)

        with patch.object(
            self.window.table, "scrollToItem", side_effect=record_scroll
        ):
            excluded = self._marker(
                frame=3_300, time=55.0, car_idx=50, driver_name="Hidden add"
            )
            excluded.include = False
            self.window._add_event(excluded)
            self.assertTrue(
                self.window.table.isRowHidden(
                    self.window._row_by_event_id[excluded.event_id]
                )
            )
            self.assertEqual([], scroll_calls)
            self.assertEqual(position, scroll.value())

            self.window._iracing_ready = True
            with patch.object(main_window_module, "NativeRecorder", _FakeRecorder):
                self.window._start_recording()
            try:
                updated.recording_status = "Recorded"
                self.window.recorder.event_done.emit(updated)
                self.assertEqual([], scroll_calls)
                self.assertEqual(position, scroll.value())
            finally:
                self.window._finish_activity("record")

            # Showing the Events again must not replay a delayed scroll jump.
            hide.setChecked(False)
            for _ in range(4):
                self.app.processEvents()
            self.assertFalse(self.window.table.isRowHidden(
                self.window._row_by_event_id[updated.event_id]
            ))
            self.assertEqual([], scroll_calls)
            self.assertEqual(position, scroll.value())

            # A visible Event still follows autoscroll exactly as #47/#48 require.
            visible = self._marker(
                frame=3_900, time=65.0, car_idx=51, driver_name="Visible add"
            )
            self.window._add_event(visible)
            self.assertEqual(
                [self.window._row_by_event_id[visible.event_id]], scroll_calls
            )
            self.assertTrue(self._event_row_is_visible(visible))

    def test_camera_picker_preserves_manual_group(self):
        self.window._camera_group_name = ""
        self.window._set_camera_group_options(self.window.camera_group_combo, 7)
        self.assertEqual(7, self.window._camera_group_value(self.window.camera_group_combo))
        self.window._apply_camera_groups([
            {"group_num": 1, "name": "TV1"},
            {"group_num": 7, "name": "Chase"},
        ])
        self.assertEqual(7, self.window._camera_group_value(self.window.camera_group_combo))
        self.assertIn("7: Chase", self.window.camera_group_combo.currentText())

    def test_default_incident_camera_resolves_chase_by_name(self):
        self.window._camera_group_name = "Chase"
        self.window._apply_camera_groups([
            {"group_num": 1, "name": "TV1"},
            {"group_num": 7, "name": "Chase"},
            {"group_num": 9, "name": "Far Chase"},
        ])
        self.assertEqual(7, self.window._camera_group_value(self.window.camera_group_combo))
        self.assertIn("7: Chase", self.window.camera_group_combo.currentText())
        self.assertEqual("Chase", self.window._settings_from_ui().camera_group_name)
        # The resolved group is what _start_recording passes to NativeRecorder.
        self.assertEqual(7, self.window._settings_from_ui().camera_group)
        self.assertEqual(1, self.window._camera_group_value(self.window.race_start_camera_combo))

    def test_missing_chase_group_keeps_saved_name(self):
        self.window._camera_group_name = "Chase"
        self.window._apply_camera_groups([{"group_num": 1, "name": "TV1"}])
        self.assertEqual(1, self.window._camera_group_value(self.window.camera_group_combo))
        self.assertEqual("Chase", self.window._settings_from_ui().camera_group_name)

    def test_user_selection_updates_saved_camera_group_name(self):
        self.window._camera_group_name = "Chase"
        self.window._apply_camera_groups([
            {"group_num": 3, "name": "TV1"},
            {"group_num": 7, "name": "Chase"},
        ])
        combo = self.window.camera_group_combo
        index = combo.findData(3)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.assertEqual(3, self.window._camera_group_value(combo))
        self.assertEqual("TV1", self.window._settings_from_ui().camera_group_name)

    def test_typed_group_clears_saved_name(self):
        self.window._camera_group_name = "Chase"
        self.window.camera_group_combo.editTextChanged.emit("12")
        self.assertEqual("", self.window._camera_group_name)

    def test_hint_evidence_shows_its_description(self):
        hint = Incident(
            time=1.0,
            kind="Spin",
            severity="Medium",
            description="High yaw rate (1.4 rad/s)",
            source="Telemetry heuristic",
        )

        self.window._add_event(hint)

        self.assertEqual("High yaw rate (1.4 rad/s)", self.window.table.item(0, 7).text())

    def test_different_cars_and_sessions_are_not_collapsed(self):
        self.window._add_event(self._marker())
        self.window._add_event(self._marker(car_idx=4, driver_name="Bob"))
        self.window._add_event(self._marker(session_num=1))

        self.assertEqual(3, self.window.table.rowCount())

    def test_provenance_and_severity_are_separate_table_axes(self):
        race_start = Incident(
            time=1.0, frame=100, session_num=0, kind="Race start", severity="Info",
            description="Race start", source="Race start detector",
        )
        marker = self._marker(frame=600, time=10.0)
        candidate = self._hint(frame=3600, time=60.0, car_idx=2, severity="Medium")

        for event in (marker, race_start, candidate):
            self.window._add_event(event)

        rows = [
            ("Race start", "—"),
            ("Replay marker", "—"),
            ("Candidate", "Medium"),
        ]
        for row, (provenance, severity) in enumerate(rows):
            with self.subTest(row=row):
                self.assertEqual(provenance, self.window.table.item(row, 5).text())
                self.assertEqual(severity, self.window.table.item(row, 6).text())
        # The placeholder is deliberately uncoloured; only a Candidate's
        # confidence gets a severity colour.
        self.assertIsNone(self.window.table.item(0, 6).data(Qt.ItemDataRole.ForegroundRole))
        self.assertIsNone(self.window.table.item(1, 6).data(Qt.ItemDataRole.ForegroundRole))
        self.assertIsNotNone(self.window.table.item(2, 6).data(Qt.ItemDataRole.ForegroundRole))

    def test_two_candidates_sharing_tape_frame_and_kind_both_get_rows(self):
        first = self._hint(
            kind="Off-track", severity="Low", frame=660, time=11.0,
            car_idx=0, driver_name="Alice", replay_tape_id="tape-a",
            event_id="evt-alice",
        )
        second = self._hint(
            kind="Off-track", severity="Low", frame=660, time=11.0,
            car_idx=1, driver_name="Bob", replay_tape_id="tape-a",
            event_id="evt-bob",
        )

        self.window._add_event(first)
        self.window._add_event(second)

        self.assertEqual(2, self.window.table.rowCount())
        self.assertEqual(
            {first.event_id, second.event_id},
            {
                self.window.table.item(row, 1).data(Qt.ItemDataRole.UserRole)
                for row in range(self.window.table.rowCount())
            },
        )
        self.assertEqual(
            ["Alice", "Bob"],
            [self.window.table.item(row, 3).text() for row in range(2)],
        )
        self.assertEqual(
            ["Off-track", "Off-track"],
            [self.window.table.item(row, 4).text() for row in range(2)],
        )

    # Settings auto-persistence and Recording-run locking.

    def test_setting_changes_persist_immediately_without_a_save_action(self):
        output_dir = str(Path(self._tmp.name) / "highlights")

        self.window.pre.setValue(7.5)
        self.window.output.setText(output_dir)
        self.window.chk_marker.setChecked(False)

        loaded = self.window.settings_store.load()
        self.assertEqual(7.5, loaded.pre_roll)
        self.assertEqual(output_dir, loaded.output_dir)
        self.assertFalse(loaded.filters["replay_marker"])
        # An explicit save would announce itself in the log; autosave does not.
        self.assertNotIn("Settings saved to", self.window.log.toPlainText())

    def test_autoscroll_preference_round_trips_and_defaults_to_enabled(self):
        checkbox = self._autoscroll_checkbox(self.window)
        self.assertTrue(checkbox.isChecked())
        self.assertTrue(self.window.settings_store.load().autoscroll_enabled)

        checkbox.setChecked(False)
        self.assertFalse(self.window.settings_store.load().autoscroll_enabled)

        with patch.object(main_window_module.QTimer, "singleShot"):
            reopened = MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)
        self.assertFalse(self._autoscroll_checkbox(reopened).isChecked())

        self._autoscroll_checkbox(reopened).setChecked(True)
        self.assertTrue(self.window.settings_store.load().autoscroll_enabled)

    def test_no_save_settings_control_is_present(self):
        buttons = self.window.findChildren(QPushButton)
        self.assertFalse(
            any("save settings" in button.text().casefold() for button in buttons),
            [button.text() for button in buttons],
        )

    def test_applying_saved_settings_does_not_rewrite_the_settings_file(self):
        store = self.window.settings_store
        seeded_thresholds = {
            "player_incident": 4,
            "offtrack": 5,
            "spin": 3.5,
            "crash": 7.0,
            "near_miss": 0.0003,
        }
        store.save(AppSettings(
            event_name="Seeded", pre_roll=6.0, candidate_thresholds=seeded_thresholds
        ))
        before = store.path.read_text(encoding="utf-8")

        self.window._apply_settings(AppSettings(
            event_name="In memory",
            pre_roll=1.0,
            candidate_thresholds={
                "player_incident": 1,
                "offtrack": 1,
                "spin": 1.15,
                "crash": 3.0,
                "near_miss": 0.00035,
            },
        ))

        self.assertEqual(before, store.path.read_text(encoding="utf-8"))
        loaded = store.load()
        self.assertEqual("Seeded", loaded.event_name)
        # The legacy crash key in the old file is ignored on load.
        expected = seeded_thresholds.copy()
        del expected["crash"]
        self.assertEqual(expected, loaded.candidate_thresholds)

    def test_ui_edit_preserves_settings_with_no_ui_control(self):
        self.window._apply_settings(AppSettings(
            race_start_corner_mode="manual_frame",
            race_start_handoff="none",
            race_start_search_seconds=42.0,
        ))

        self.window.intro_seconds.setValue(9.5)

        loaded = self.window.settings_store.load()
        self.assertEqual(9.5, loaded.intro_seconds)
        self.assertEqual("manual_frame", loaded.race_start_corner_mode)
        self.assertEqual("none", loaded.race_start_handoff)
        self.assertEqual(42.0, loaded.race_start_search_seconds)

    def test_recording_run_locks_settings_and_restores_them(self):
        controls = (
            self.window.pre,
            self.window.output,
            self.window.camera_group_combo,
            self.window.overlay_enabled,
            self.window.chk_marker,
        )
        self.assertTrue(all(control.isEnabled() for control in controls))

        self.window._begin_activity("record")
        try:
            self.assertFalse(any(control.isEnabled() for control in controls))
        finally:
            self.window._finish_activity("record")

        self.assertTrue(all(control.isEnabled() for control in controls))

    def test_non_record_activity_does_not_lock_settings(self):
        controls = (
            self.window.pre,
            self.window.output,
            self.window.camera_group_combo,
            self.window.overlay_enabled,
            self.window.chk_marker,
        )

        self.window._begin_activity("official")
        try:
            self.assertTrue(all(control.isEnabled() for control in controls))
        finally:
            self.window._finish_activity("official")

    def test_changes_during_a_recording_run_are_not_persisted(self):
        self.window._begin_activity("record")
        try:
            self.window.pre.setValue(11.0)
            self.assertNotEqual(11.0, self.window.settings_store.load().pre_roll)
        finally:
            self.window._finish_activity("record")

    def test_autosaved_settings_are_shown_when_reopened(self):
        output_dir = str(Path(self._tmp.name) / "reopened")
        self.window.pre.setValue(8.5)
        self.window.output.setText(output_dir)
        self.window.chk_marker.setChecked(False)

        with patch.object(main_window_module.QTimer, "singleShot"):
            reopened = MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)

        self.assertEqual(8.5, reopened.pre.value())
        self.assertEqual(output_dir, reopened.output.text())
        self.assertFalse(reopened.chk_marker.isChecked())

    def test_candidate_threshold_widgets_persist_immediately(self):
        for key, (attribute, value) in self._threshold_values().items():
            with self.subTest(key=key):
                getattr(self.window, attribute).setValue(value)
                loaded = self.window.settings_store.load()
                self.assertEqual(value, loaded.candidate_thresholds[key])
        # Autosave stays silent; an explicit save would announce itself.
        self.assertNotIn("Settings saved to", self.window.log.toPlainText())

    def test_reopened_window_shows_persisted_candidate_thresholds(self):
        for _key, (attribute, value) in self._threshold_values().items():
            getattr(self.window, attribute).setValue(value)

        with patch.object(main_window_module.QTimer, "singleShot"):
            reopened = MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)

        for key, (attribute, value) in self._threshold_values().items():
            with self.subTest(key=key):
                self.assertEqual(value, getattr(reopened, attribute).value())
                self.assertEqual(value, reopened._settings_from_ui().candidate_thresholds[key])

    def test_candidate_threshold_widgets_lock_during_a_recording_run(self):
        controls = tuple(
            getattr(self.window, attribute)
            for attribute, _value in self._threshold_values().values()
        )
        self.assertTrue(all(control.isEnabled() for control in controls))

        self.window._begin_activity("record")
        try:
            self.assertFalse(any(control.isEnabled() for control in controls))
        finally:
            self.window._finish_activity("record")

        self.assertTrue(all(control.isEnabled() for control in controls))

    def test_session_checkbox_autosaves_and_locks_during_a_recording_run(self):
        self.window._session_options = [{
            "num": 3,
            "session_type": "Race",
            "session_name": "Race 1",
            "label": "Race",
        }]
        self.window._rebuild_session_checkboxes()
        checkbox = self.window._session_checkboxes[3]
        self.assertTrue(checkbox.isEnabled())

        checkbox.setChecked(False)
        loaded = self.window.settings_store.load()
        self.assertEqual("custom", loaded.scan_sessions_mode)
        self.assertEqual([], loaded.scan_session_nums)

        self.window._begin_activity("record")
        try:
            self.assertFalse(checkbox.isEnabled())
        finally:
            self.window._finish_activity("record")
        self.assertTrue(checkbox.isEnabled())

    def test_repeated_save_failures_show_one_warning(self):
        with patch.object(self.window.settings_store, "save", side_effect=OSError("disk full")), \
                patch.object(main_window_module.QMessageBox, "warning") as warning:
            self.window.pre.setValue(5.0)
            self.window.output.setText("C:/unsaved")

        self.assertEqual(1, warning.call_count)
        self.assertEqual(
            2, self.window.log.toPlainText().count("ERROR: Could not save settings")
        )

        # A success clears the latch, so a later failure warns again.
        with patch.object(self.window.settings_store, "save"), \
                patch.object(main_window_module.QMessageBox, "warning") as no_warning:
            self.window.pre.setValue(6.0)
        self.assertEqual(0, no_warning.call_count)

        with patch.object(self.window.settings_store, "save", side_effect=OSError("again")), \
                patch.object(main_window_module.QMessageBox, "warning") as warning_again:
            self.window.output.setText("C:/still-unsaved")
        self.assertEqual(1, warning_again.call_count)

    def test_session_quick_buttons_stay_disabled_without_sessions(self):
        self.assertFalse(self.window.sessions_current_btn.isEnabled())
        self.assertFalse(self.window.sessions_all_btn.isEnabled())

        self.window._begin_activity("official")
        try:
            self.assertFalse(self.window.sessions_current_btn.isEnabled())
            self.assertFalse(self.window.sessions_all_btn.isEnabled())
        finally:
            self.window._finish_activity("official")

    def test_discovery_gated_until_check_iracing_succeeds(self):
        # Fresh window starts unavailable for discovery/recording.
        self.assertFalse(self.window._iracing_ready)
        self.assertFalse(self.window.scan_btn.isEnabled())
        self.assertFalse(self.window.hints_btn.isEnabled())
        self.assertFalse(self.window.race_start_scan_btn.isEnabled())
        self.assertFalse(self.window.record_btn.isEnabled())
        self.assertIn("Check iRacing", self.window.connection_status.text())

        with patch.object(main_window_module.QMessageBox, "warning") as warning:
            self.window._start_official_scan()
        warning.assert_called_once()
        self.assertIn("Check iRacing", warning.call_args.args[2])

        # Successful preflight enables discovery; recording still needs events.
        self.window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [{"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"}],
        })
        self.assertTrue(self.window.scan_btn.isEnabled())
        self.assertTrue(self.window.hints_btn.isEnabled())
        self.assertTrue(self.window.race_start_scan_btn.isEnabled())
        self.assertFalse(self.window.record_btn.isEnabled())

        self.window._add_event(self._marker(session_num=2))
        self.window._update_controls()
        self.assertTrue(self.window.record_btn.isEnabled())

    def test_official_scan_adds_rows_live_and_completion_does_not_duplicate(self):
        self.window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"},
            ],
        })
        marker = self._marker(frame=100, session_num=2, time=1.0)
        scanners = []

        def scan_factory(*args, **kwargs):
            scanner = _FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        logs = []
        self.window._log = logs.append
        with patch.object(main_window_module, "ReplayMarkerScan", scan_factory), \
                patch.object(main_window_module, "_fetch_driver_names", return_value={}):
            self.window._start_official_scan()
            self.assertEqual(0, self.window.table.rowCount())

            scanners[0].marker_found.emit(marker)
            # The row exists before any completion record arrives.
            self.assertEqual(1, self.window.table.rowCount())
            self.assertEqual([marker.event_id], [
                self.window.table.item(row, 1).data(Qt.ItemDataRole.UserRole)
                for row in range(self.window.table.rowCount())
            ])
            self.assertEqual(["Found 1 replay marker(s)…"], logs[-1:])
            self.assertTrue(scanners[0].started)
            self.assertEqual({2}, scanners[0].selected_session_nums)

            scanners[0].completed.emit(
                ReplayMarkerScanResult(STOP_END_OF_TAPE, (2,))
            )

        # Completion carries no Events and must never re-add the marker.
        self.assertEqual(1, self.window.table.rowCount())
        self.assertEqual([marker], self.window.incidents)
        self.assertEqual(1, logs.count("Found 1 replay marker(s)…"))
        self.assertEqual("Replay markers ready", self.window.connection_status.text())
        self.assertEqual(100, self.window.progress.value())

    def test_official_scan_stop_reason_selects_status_without_rewriting_rows(self):
        self.window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"},
            ],
        })
        scanners = []

        def scan_factory(*args, **kwargs):
            scanner = _FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        cases = (
            (STOP_END_OF_TAPE, "Replay markers ready", ""),
            (STOP_FALLBACK_STOP, "Replay markers ready", ""),
            (STOP_LIMIT_REACHED, "Replay marker limit reached", ""),
            (STOP_CANCELLED, "Scan cancelled", ""),
            (STOP_ERROR, "Replay marker scan failed", "SDK unavailable"),
        )
        with patch.object(main_window_module, "ReplayMarkerScan", scan_factory), \
                patch.object(main_window_module, "_fetch_driver_names", return_value={}), \
                patch.object(main_window_module.QMessageBox, "warning") as warning:
            for index, (stop_reason, expected_status, error) in enumerate(cases):
                with self.subTest(stop_reason=stop_reason):
                    self.window._start_official_scan()
                    scanners[-1].marker_found.emit(
                        self._marker(frame=100 + index, session_num=2, time=float(index))
                    )
                    rows_before = self.window.table.rowCount()
                    scanners[-1].completed.emit(
                        ReplayMarkerScanResult(stop_reason, (2,), error)
                    )

                    self.assertEqual(expected_status, self.window.connection_status.text())
                    self.assertEqual(rows_before, self.window.table.rowCount())
                    self.assertEqual(100, self.window.progress.value())

        warning.assert_called_once_with(self.window, "irHighlights", "SDK unavailable")

    def test_discovery_is_additive_and_scoped_to_current_replay_session(self):
        self.window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 1, "session_type": "Practice", "session_name": "Practice", "label": "Practice (S1)"},
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"},
            ],
        })
        # Default scope is current Replay Session.
        self.assertEqual({2}, self.window._selected_scan_session_nums())

        first = self._marker(frame=100, session_num=2, time=1.0)
        second = self._marker(frame=200, session_num=2, time=2.0)
        other_session = self._marker(frame=150, session_num=1, time=1.5)

        scanners = []

        def scan_factory(*args, **kwargs):
            scanner = _FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        with patch.object(main_window_module, "ReplayMarkerScan", scan_factory), \
                patch.object(main_window_module, "_fetch_driver_names", return_value={}):
            self.window._start_official_scan()
            scanners[0].marker_found.emit(first)
            scanners[0].completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (2,)))
            self.assertEqual(1, self.window.table.rowCount())

            self.window._start_official_scan()
            scanners[1].marker_found.emit(second)
            scanners[1].completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (2,)))

        # Additive: both Events remain.
        self.assertEqual(2, self.window.table.rowCount())
        self.assertEqual({100, 200}, {e.frame for e in self.window.incidents})

        # Scan scope stays the current Replay Session, but the review table
        # hides nothing: an Event from another Session still gets a row.
        self.window._add_event(other_session)
        self.assertEqual(3, len(self.window.incidents))
        self.assertEqual(3, self.window.table.rowCount())
        self.assertEqual({1, 2}, {e.session_num for e in self.window.incidents})

    def test_review_table_workflow_keeps_visibility_defaults_and_edits(self):
        # Two replay sessions are available; start scoped to the current S2,
        # then include both sessions so every discovered Event is genuinely
        # eligible for the table regardless of its Session.
        self.window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 1, "session_type": "Practice", "session_name": "Practice", "label": "Practice (S1)"},
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"},
            ],
        })
        self.window.sessions_all_btn.click()
        # Spin starts out disabled: a creation-time inclusion default, not a
        # reason to hide a row.
        self.window.chk_spin.setChecked(False)

        marker_id = make_event_id("tape-review", 600, "Replay incident marker")
        spin_id = make_event_id("tape-review", 660, "Spin")
        other_id = make_event_id("tape-review", 300, "Replay incident marker", "s1")
        later_spin_id = make_event_id("tape-review", 720, "Spin", "dana")

        marker = self._marker(
            event_id=marker_id, frame=600, time=10.0, session_num=2, driver_name="Alice",
        )
        spin = self._hint(
            event_id=spin_id, kind="Spin", severity="Medium", source="Telemetry heuristic",
            frame=660, time=11.0, session_num=2, car_idx=4, driver_name="Bob",
        )
        other_session = self._marker(
            event_id=other_id, frame=300, time=5.0, session_num=1, driver_name="Carol",
        )
        later_spin = self._hint(
            event_id=later_spin_id, kind="Spin", severity="Medium", source="Telemetry heuristic",
            frame=720, time=12.0, session_num=2, car_idx=5, driver_name="Dana",
        )

        scanners = []

        def scan_factory(*args, **kwargs):
            scanner = _FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        def row_for(event_id):
            for row in range(self.window.table.rowCount()):
                item = self.window.table.item(row, 1)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == event_id:
                    return row
            self.fail(f"No table row for Event {event_id}")

        with patch.object(main_window_module, "ReplayMarkerScan", scan_factory), \
                patch.object(main_window_module, "_fetch_driver_names", return_value={}):
            self.window._start_official_scan()
            for event in (marker, spin, other_session):
                scanners[0].marker_found.emit(event)
            scanners[0].completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (1, 2)))

            # (a) Every discovered Event has a row: the disabled-source Spin
            # and the Event from another Replay Session are both visible.
            self.assertEqual(3, self.window.table.rowCount())
            self.assertEqual(
                {marker_id, spin_id, other_id},
                {
                    self.window.table.item(row, 1).data(Qt.ItemDataRole.UserRole)
                    for row in range(self.window.table.rowCount())
                },
            )
            spin_row = row_for(spin_id)
            self.assertFalse(self.window.table.cellWidget(spin_row, 0).isChecked())
            self.assertEqual("Bob", self.window.table.item(spin_row, 3).text())
            other_row = row_for(other_id)
            self.assertIn("S1", self.window.table.item(other_row, 2).text())

            # (b) Toggling a Review filter retroactively changes Include on
            # matching Events already in the table, leaves Drivers untouched,
            # and never hides a row. Later matching Events inherit the default.
            self.window.chk_spin.setChecked(True)
            self.assertTrue(self.window.table.cellWidget(spin_row, 0).isChecked())
            self.assertTrue(spin.include)
            self.assertEqual("Bob", self.window.table.item(spin_row, 3).text())
            self.assertEqual(3, self.window.table.rowCount())
            self.assertFalse(self.window.table.isRowHidden(spin_row))
            marker_row = row_for(marker_id)
            self.assertTrue(self.window.table.cellWidget(marker_row, 0).isChecked())
            self.assertEqual("Alice", self.window.table.item(marker_row, 3).text())
            self.assertTrue(self.window.table.cellWidget(other_row, 0).isChecked())
            self.assertEqual("Carol", self.window.table.item(other_row, 3).text())

            self.window._start_official_scan()
            scanners[1].marker_found.emit(later_spin)
            scanners[1].completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (2,)))
            self.assertEqual(4, self.window.table.rowCount())
            later_row = row_for(later_spin_id)
            self.assertTrue(self.window.table.cellWidget(later_row, 0).isChecked())
            self.assertEqual("Dana", self.window.table.item(later_row, 3).text())

            # (c) A user edits one row, then a fresh object with the SAME stable
            # id is rediscovered with conflicting values. The reviewed Event
            # wins: row count, identity, inclusion, Drivers and run-owned
            # recording fields all survive.
            self.window.table.cellWidget(marker_row, 0).setChecked(False)
            self.window.table.item(marker_row, 3).setText("Alice, Carol")
            marker.recording_status = "Recorded"
            marker.output_path = "C:/clips/marker.mp4"

            fresh_marker = self._marker(
                event_id=marker_id, frame=600, time=10.0, session_num=2,
                driver_name="Zed", driver_names=["Zed"], include=True,
            )
            fresh_marker.recording_status = "Pending"
            fresh_marker.output_path = None
            self.window._start_official_scan()
            scanners[2].marker_found.emit(fresh_marker)
            scanners[2].completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (2,)))

            self.assertEqual(4, self.window.table.rowCount())
            marker_row = row_for(marker_id)
            self.assertEqual(
                marker_id, self.window.table.item(marker_row, 1).data(Qt.ItemDataRole.UserRole)
            )
            self.assertFalse(self.window.table.cellWidget(marker_row, 0).isChecked())
            self.assertEqual("Alice, Carol", self.window.table.item(marker_row, 3).text())
            reviewed = next(e for e in self.window.incidents if e.event_id == marker_id)
            self.assertIs(marker, reviewed)
            self.assertFalse(reviewed.include)
            self.assertEqual(["Alice", "Carol"], reviewed.driver_names)
            self.assertTrue(reviewed.drivers_edited)
            self.assertEqual("Recorded", reviewed.recording_status)
            self.assertEqual("C:/clips/marker.mp4", reviewed.output_path)

            # (d) A table rebuild keeps every row, the stable identity, the
            # review edits and the dim state of the excluded Event.
            self.window._rebuild_event_table()
            self.assertEqual(4, self.window.table.rowCount())
            marker_row = row_for(marker_id)
            marker_checkbox = self.window.table.cellWidget(marker_row, 0)
            self.assertFalse(marker_checkbox.isChecked())
            self.assertTrue(marker_checkbox.property("excluded"))
            self.assertFalse(self.window.table.isRowHidden(marker_row))
            self.assertEqual("Alice, Carol", self.window.table.item(marker_row, 3).text())
            self.assertIs(marker, next(
                event for event in self.window.incidents if event.event_id == marker_id
            ))
            self.assertFalse(marker.include)
            self.assertEqual("Recorded", marker.recording_status)
            self.assertEqual("C:/clips/marker.mp4", marker.output_path)

            # (e) A Recording run receives exactly the Events whose Include
            # checkbox is on in the table.
            recorder_calls = []

            class FakeRecorder:
                def __init__(self, events, *args, **kwargs):
                    recorder_calls.append(events)
                    self.status = _GuiSignal()
                    self.progress = _GuiSignal()
                    self.event_done = _GuiSignal()
                    self.error = _GuiSignal()
                    self.done = _GuiSignal()
                    self.cancelled = _GuiSignal()
                    self.finished = _GuiSignal()

                def start(self):
                    return None

                def stop(self):
                    return None

                def isRunning(self):
                    return False

            with patch.object(main_window_module, "NativeRecorder", FakeRecorder):
                self.window._start_recording()
            try:
                self.assertEqual([other_session, spin, later_spin], recorder_calls[0])
            finally:
                self.window._finish_activity("record")

    def test_manual_race_start_marks_override_heuristic_detection(self):
        self.window._iracing_ready = True
        self.window.race_start_enabled.setChecked(True)
        self.window.race_start_auto_detect.setChecked(True)
        self.window._manual_race_start = main_window_module.ManualRaceStart(frame=1234, session_num=2, session_time=12.34)
        self.window._manual_race_corner = main_window_module.ManualRaceCorner(frame=1300)

        captured = {}

        class _Signal:
            def connect(self, *args, **kwargs):
                return None

        class FakeRaceScanner:
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)
                self.status = _Signal()
                self.progress = _Signal()
                self.incident_found = _Signal()
                self.error = _Signal()
                self.scan_complete = _Signal()
                self.finished_scan = _Signal()

            def start(self):
                return None

            def stop(self):
                return None

            def isRunning(self):
                return False

        with patch.object(main_window_module, "RaceStartScanner", FakeRaceScanner):
            self.window._start_race_start_scan()

        self.assertEqual(1234, captured["manual_start"].frame)
        self.assertEqual(1300, captured["manual_corner"].frame)
        self.assertTrue(captured["auto_detect"])

    def _run_candidate_scan(self, samples):
        """Feed samples through an explicit Find candidates scan."""

        scanners = []

        def scanner_factory(*args, **kwargs):
            scanner = _FakeScanner(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        with patch.object(main_window_module, "TelemetryHintScanner", scanner_factory), \
                patch.object(main_window_module, "_fetch_driver_names", return_value={}):
            self.window._start_hint_scan()
            scanner = scanners[0]
            for sample in samples:
                scanner.sample_ready.emit(sample)
            self.window._hint_scan_finished()
        return scanner

    def _table_kinds(self):
        return [
            self.window.table.item(row, 4).text()
            for row in range(self.window.table.rowCount())
        ]

    def test_replay_marker_scan_is_opt_in_for_candidates(self):
        self.window._iracing_ready = True
        marker = self._marker(time=1.0, frame=60, car_idx=3)
        scanners = []

        def marker_factory(*args, **kwargs):
            scanner = _FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        with patch.object(main_window_module, "ReplayMarkerScan", marker_factory), \
                patch.object(main_window_module, "_fetch_driver_names", return_value={}):
            self.window._start_official_scan()
            marker_scanner = scanners[0]
            marker_scanner.marker_found.emit(marker)
            # The marker scan emits only Replay markers; telemetry Candidates
            # never appear unless the user starts a separate Candidate scan.
            marker_scanner.completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (0,)))

        self.assertEqual(["Replay incident marker"], self._table_kinds())

        self._run_candidate_scan([self._telemetry(), self._candidate_sample()])
        self.assertEqual(
            {"Replay incident marker", "Spin", "Off-track", "Near-miss candidate"},
            set(self._table_kinds()),
        )

    def test_spin_threshold_widget_suppresses_only_spin_candidates(self):
        self.window._iracing_ready = True
        self.window.threshold_spin.setValue(2.0)  # above the sample's 1.4 rad/s

        self._run_candidate_scan([self._telemetry(), self._candidate_sample()])

        kinds = self._table_kinds()
        self.assertNotIn("Spin", kinds)
        self.assertIn("Off-track", kinds)
        self.assertIn("Near-miss candidate", kinds)
        loaded = self.window.settings_store.load()
        self.assertEqual(2.0, loaded.candidate_thresholds["spin"])
        defaults = AppSettings().candidate_thresholds
        for key in ("offtrack", "near_miss"):
            with self.subTest(key=key):
                self.assertEqual(defaults[key], loaded.candidate_thresholds[key])

    def test_extreme_acceleration_produces_no_removed_kind_but_other_kinds_fire(self):
        self.window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 1, "session_type": "Practice", "session_name": "Practice", "label": "Practice (S1)"},
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"},
            ],
        })
        # Extreme player-car g forces used to create repeated Possible crash
        # rows; the same sample still drives the other proximity-based rules.
        high_g = self._telemetry(
            replay_time=101.0,
            frame=6060,
            replay_session_num=2,
            yaw_rate=1.4,
            lat_accel=25.0,
            long_accel=-25.0,
            car_track_surfaces=[
                SURFACE_ON_TRACK, SURFACE_ON_TRACK,
                SURFACE_OFF_TRACK, SURFACE_ON_TRACK,
            ],
            car_lap_dist_pct=[0.5, 0.5001, 0.6, 0.7],
        )
        # A later, well-separated sample raises the player incident counter so
        # that rule fires without collapsing onto the same-car Spin row.
        later = self._telemetry(
            replay_time=110.0, frame=6200, replay_session_num=2, player_incidents=1
        )
        scanner = self._run_candidate_scan([
            self._telemetry(replay_session_num=2), high_g, later,
        ])

        kinds = self._table_kinds()
        self.assertNotIn("Possible crash", kinds)
        self.assertEqual(
            {"Spin", "Off-track", "Near-miss candidate", "Player incident count"},
            set(kinds),
        )
        # Session scope is unchanged: the Candidate scan still targets the
        # current Replay Session only.
        self.assertEqual({2}, scanner.selected_session_nums)
        # The standard false-positive warning survives the removal.
        self.assertIn("Candidates may be false positives", self.window.log.toPlainText())

    def test_legacy_crash_settings_open_clean_and_are_dropped_on_next_save(self):
        path = self.window.settings_store.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "filters": {"crash": True, "spin": False},
            "candidate_thresholds": {
                "player_incident": 2,
                "offtrack": 3,
                "spin": 2.25,
                "crash": 9.5,
                "near_miss": 0.0002,
            },
            "scan_sessions_mode": "all",
        }), encoding="utf-8")

        with patch.object(main_window_module.QTimer, "singleShot"):
            reopened = MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)

        # No UI residue for the removed kind; the remaining values still load.
        self.assertFalse(hasattr(reopened, "chk_crash"))
        self.assertFalse(hasattr(reopened, "threshold_crash"))
        self.assertNotIn("crash", reopened.filter_checkboxes)
        self.assertFalse(reopened.chk_spin.isChecked())
        self.assertEqual(2.25, reopened.threshold_spin.value())
        self.assertEqual("all", reopened._scan_sessions_mode)

        # The next ordinary save omits the legacy key from both mappings.
        reopened.intro_seconds.setValue(9.5)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("crash", saved["filters"])
        self.assertNotIn("crash", saved["candidate_thresholds"])
        self.assertEqual(2.25, saved["candidate_thresholds"]["spin"])

    @staticmethod
    def _layout_holding(parent, layout_type, widgets):
        """Find a layout whose direct child widgets include all given widgets."""

        for layout in parent.findChildren(layout_type):
            children = [layout.itemAt(index).widget() for index in range(layout.count())]
            if all(widget in children for widget in widgets):
                return layout
        return None

    def test_controls_is_first_grid_cell_with_discovery_row_and_action_grid(self):
        grid_host = self.window.findChild(QWidget, "settingsGrid")
        self.assertIsNotNone(grid_host)
        grid = grid_host.layout()
        self.assertIsInstance(grid, QGridLayout)
        controls = grid.itemAtPosition(0, 0).widget()
        self.assertEqual("controlsSection", controls.objectName())
        self.assertEqual("Controls", controls.title())
        self.assertEqual("Recording settings", grid.itemAtPosition(0, 1).widget().title())
        self.assertEqual("Sessions to scan", grid.itemAtPosition(1, 0).widget().title())
        self.assertIs(self.window.race_start_section, grid.itemAtPosition(1, 1).widget())
        self.assertEqual("Candidate thresholds", grid.itemAtPosition(2, 0).widget().title())
        self.assertIs(self.window.overlay_section, grid.itemAtPosition(2, 1).widget())

        discovery = self._layout_holding(
            controls,
            QHBoxLayout,
            (self.window.preflight_btn, self.window.scan_btn, self.window.hints_btn),
        )
        self.assertIsNotNone(discovery)
        row = [discovery.itemAt(index).widget() for index in range(discovery.count())]
        self.assertLess(row.index(self.window.preflight_btn), row.index(self.window.scan_btn))
        self.assertLess(row.index(self.window.scan_btn), row.index(self.window.hints_btn))

        action_host = self.window.findChild(QWidget, "actionGrid")
        self.assertIsNotNone(action_host)
        self.assertIs(action_host.parent(), controls)
        actions = action_host.layout()
        self.assertIsInstance(actions, QGridLayout)
        self.assertIs(self.window.jump_btn, actions.itemAtPosition(0, 0).widget())
        self.assertIs(self.window.record_btn, actions.itemAtPosition(0, 1).widget())
        self.assertIs(self.window.stop_btn, actions.itemAtPosition(1, 0).widget())
        # Stop safely occupies both action columns.
        self.assertIs(self.window.stop_btn, actions.itemAtPosition(1, 1).widget())
        self.assertIs(self.window.clear_events_btn, actions.itemAtPosition(2, 0).widget())
        # Clear event table occupies both action columns.
        self.assertIs(self.window.clear_events_btn, actions.itemAtPosition(2, 1).widget())
        # The old bottom action row and the visible session note are gone.
        self.assertIsNone(
            self._layout_holding(
                self.window.centralWidget(),
                QHBoxLayout,
                (self.window.jump_btn, self.window.stop_btn),
            )
        )
        self.assertFalse(
            any(
                "The recorder connects to the live iRacing session" in label.text()
                for label in self.window.findChildren(QLabel)
            )
        )
        self.assertFalse(
            any(
                isinstance(box, QGroupBox) and box.title() == "iRacing session"
                for box in self.window.findChildren(QGroupBox)
            )
        )

    def test_action_gating_follows_connection_selection_and_included_events(self):
        window = self.window
        self.assertTrue(window.preflight_btn.isEnabled())
        for button in (
            window.scan_btn, window.hints_btn, window.jump_btn,
            window.record_btn, window.stop_btn, window.clear_events_btn,
        ):
            with self.subTest(button=button.text()):
                self.assertFalse(button.isEnabled())

        window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [{"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"}],
        })
        self.assertTrue(window.scan_btn.isEnabled())
        self.assertTrue(window.hints_btn.isEnabled())
        self.assertFalse(window.jump_btn.isEnabled())  # no selected Event
        self.assertFalse(window.record_btn.isEnabled())  # no Events yet
        self.assertFalse(window.clear_events_btn.isEnabled())  # no Events yet

        window._add_event(self._marker(session_num=2, include=False))
        self.assertFalse(window.record_btn.isEnabled())
        self.assertTrue(window.clear_events_btn.isEnabled())
        checkbox = window.table.cellWidget(0, 0)
        self.assertFalse(checkbox.isChecked())
        checkbox.setChecked(True)
        self.assertTrue(window.record_btn.isEnabled())

        window.table.selectRow(0)
        self.assertTrue(window.jump_btn.isEnabled())
        checkbox.setChecked(False)
        self.assertFalse(window.record_btn.isEnabled())

    def test_clear_events_button_empties_review_table_and_resets_controls(self):
        window = self.window
        window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"}
            ],
        })
        marker = self._marker(session_num=2)
        spin = self._hint(
            kind="Spin", frame=660, time=11.0, session_num=2,
            car_idx=4, driver_name="Bob",
        )
        window._add_event(marker)
        window._add_event(spin)
        window.table.selectRow(0)
        window.progress.setRange(0, 250)
        window.progress.setValue(125)
        window.pre.setValue(3.5)
        manual_start = object()
        manual_corner = object()
        window._manual_race_start = manual_start
        window._manual_race_corner = manual_corner
        window._official_markers_accepted = 3
        window._hint_scan_failed = True
        connection_before = (
            window._iracing_ready,
            window._connection_state,
            window._current_replay_session_num,
        )
        sessions_before = (
            list(window._session_options),
            window._scan_sessions_mode,
            list(window._scan_session_nums),
            window._selected_scan_session_nums(),
        )
        settings_before = (window.pre.value(), window._current_settings)
        marks_before = (window._manual_race_start, window._manual_race_corner)
        counters_before = (
            window._official_markers_accepted,
            window._hint_scan_failed,
        )
        self.assertEqual(2, window.table.rowCount())
        self.assertTrue(window.jump_btn.isEnabled())
        self.assertTrue(window.record_btn.isEnabled())
        self.assertTrue(window.clear_events_btn.isEnabled())

        window.clear_events_btn.click()

        self.assertEqual(0, window.table.rowCount())
        self.assertEqual([], window.incidents)
        self.assertEqual({}, window._events_by_id)
        self.assertEqual({}, window._row_by_event_id)
        self.assertEqual(0, window.progress.minimum())
        self.assertEqual(100, window.progress.maximum())
        self.assertEqual(0, window.progress.value())
        self.assertEqual("0 of 0 Events included", window.filter_count.text())
        self.assertFalse(window.jump_btn.isEnabled())
        self.assertFalse(window.record_btn.isEnabled())
        self.assertFalse(window.clear_events_btn.isEnabled())
        self.assertIn(
            "Cleared 2 Events from the review table.",
            window.log.toPlainText(),
        )

        # Clearing the review table is separate from connection, session,
        # settings, manual marks and scan state.
        self.assertEqual(connection_before, (
            window._iracing_ready,
            window._connection_state,
            window._current_replay_session_num,
        ))
        self.assertEqual(sessions_before, (
            list(window._session_options),
            window._scan_sessions_mode,
            list(window._scan_session_nums),
            window._selected_scan_session_nums(),
        ))
        self.assertEqual(
            settings_before, (window.pre.value(), window._current_settings)
        )
        self.assertEqual(
            marks_before, (window._manual_race_start, window._manual_race_corner)
        )
        self.assertEqual(counters_before, (
            window._official_markers_accepted,
            window._hint_scan_failed,
        ))

        window._add_event(self._marker(frame=720, time=12.0, session_num=2))
        self.assertEqual(1, window.table.rowCount())
        self.assertTrue(window.clear_events_btn.isEnabled())

    def test_stop_safely_is_enabled_during_every_active_operation(self):
        window = self.window
        self.assertFalse(window.stop_btn.isEnabled())
        window._add_event(self._marker())
        self.assertTrue(window.clear_events_btn.isEnabled())
        for activity in (
            "preflight", "official", "hints", "race_start", "jump", "record",
        ):
            with self.subTest(activity=activity):
                window._begin_activity(activity)
                try:
                    self.assertTrue(window.stop_btn.isEnabled())
                    self.assertFalse(window.clear_events_btn.isEnabled())
                    # Only a Recording run locks the settings controls.
                    self.assertEqual(window.pre.isEnabled(), activity != "record")
                finally:
                    window._finish_activity(activity)
                self.assertFalse(window.stop_btn.isEnabled())
                self.assertTrue(window.pre.isEnabled())
                self.assertTrue(window.clear_events_btn.isEnabled())

    def test_stop_safely_stays_enabled_and_is_idempotent_after_a_stop_request(self):
        window = self.window
        cases = (
            ("official", "scanner"),
            ("hints", "hint_scanner"),
            ("race_start", "race_start_scanner"),
            ("jump", "jump_worker"),
            ("record", "recorder"),
        )
        for activity, worker_name in cases:
            with self.subTest(activity=activity):
                worker = _StoppableWorker()
                setattr(window, worker_name, worker)
                window._begin_activity(activity)
                prior_stop_logs = window.log.toPlainText().count("Stop requested")
                try:
                    window._stop_all()
                    self.assertTrue(window.stop_btn.isEnabled())
                    self.assertEqual(activity, window._activity)
                    self.assertEqual(1, worker.stop_calls)
                    window._stop_all()
                    self.assertTrue(window.stop_btn.isEnabled())
                    self.assertEqual(1, worker.stop_calls)
                    self.assertEqual(
                        prior_stop_logs + 1,
                        window.log.toPlainText().count("Stop requested"),
                    )
                    window._finish_activity(activity)
                    self.assertFalse(window.stop_btn.isEnabled())
                finally:
                    setattr(window, worker_name, None)
                    window._finish_activity(activity)

    def test_title_row_connection_icon_is_the_only_visible_status_indicator(self):
        window = self.window
        title_host = window.findChild(QWidget, "titleRow")
        self.assertIsNotNone(title_host)
        title_layout = title_host.layout()
        self.assertIsInstance(title_layout, QHBoxLayout)
        widgets = [
            title_layout.itemAt(index).widget()
            for index in range(title_layout.count())
        ]
        widgets = [widget for widget in widgets if widget is not None]
        self.assertEqual("title", widgets[0].objectName())
        self.assertEqual("irHighlights", widgets[0].text())
        self.assertIs(window.connection_icon, widgets[-1])
        self.assertEqual("connectionIcon", window.connection_icon.objectName())
        self.assertGreater(
            widgets.index(window.connection_icon), widgets.index(widgets[0])
        )

        glyph = window.connection_icon.text().strip()
        self.assertTrue(glyph)
        self.assertLessEqual(len(glyph), 2)
        self.assertIn("not connected", window.connection_icon.toolTip().casefold())
        self.assertIn("check iRacing", window.connection_icon.toolTip())
        self.assertIn("connection status", window.connection_icon.accessibleName().casefold())
        self.assertIn("not connected", window.connection_icon.accessibleName().casefold())

        status = window.findChild(QLabel, "connectionStatus")
        self.assertIs(status, window.connection_status)
        self.assertTrue(status.isHidden())
        self.assertIn("Check iRacing", status.text())

        # Free-form status text alone cannot change the icon; only the
        # authoritative connection state can.
        window.connection_status.setText("Checking iRacing…")
        self.assertEqual("Checking iRacing…", status.text())
        self.assertEqual(glyph, window.connection_icon.text())
        self.assertIn("not connected", window.connection_icon.accessibleName().casefold())

        window._set_connection_state("checking")
        self.assertNotEqual(glyph, window.connection_icon.text())
        self.assertIn("checking", window.connection_icon.accessibleName().casefold())
        self.assertIn("Checking iRacing", window.connection_icon.toolTip())

        window._preflight_checked({
            "connected": True,
            "replay_loaded": True,
        })
        self.assertIn("iRacing connected", window.connection_icon.toolTip())
        self.assertEqual("●", window.connection_icon.text())
        self.assertIn("connected", window.connection_icon.accessibleName().casefold())
        self.assertNotIn("not connected", window.connection_icon.accessibleName().casefold())

        with patch.object(main_window_module.QMessageBox, "warning"):
            window._preflight_error("SDK unavailable")
        self.assertIn("unavailable", window.connection_icon.toolTip().casefold())
        self.assertIn("unavailable", window.connection_icon.accessibleName().casefold())
        self.assertNotEqual("●", window.connection_icon.text())

        visible_status_labels = [
            label for label in window.findChildren(QLabel)
            if label.text() == status.text() and not label.isHidden()
        ]
        self.assertEqual([], visible_status_labels)
        controls = window.findChild(QWidget, "controlsSection")
        self.assertFalse(
            any(
                "Check iRacing before discovery" in label.text()
                for label in controls.findChildren(QLabel) if not label.isHidden()
            )
        )

    def test_connection_icon_stays_connected_across_non_connection_statuses(self):
        window = self.window
        window._iracing_ready = True
        window._preflight_checked({"connected": True, "replay_loaded": True})

        for text in (
            "Scan cancelled",
            "Native-only (diagnostic) run complete",
            "Recording failed • no Final video",
        ):
            with self.subTest(status=text):
                window.connection_status.setText(text)
                self.assertEqual("●", window.connection_icon.text())
                self.assertIn("#7fd6a0", window.connection_icon.styleSheet())
                name = window.connection_icon.accessibleName().casefold()
                self.assertIn("connection status", name)
                self.assertIn("connected", name)
                self.assertNotIn("not connected", name)
                self.assertNotIn("unavailable", name)
                # The connection tooltip survives unrelated status text.
                self.assertIn("iRacing connected", window.connection_icon.toolTip())
                self.assertTrue(window.connection_status.isHidden())

    def test_connection_icon_tracks_preflight_lifecycle_states(self):
        window = self.window
        icon = window.connection_icon

        self.assertEqual("not_connected", window._connection_state)
        self.assertEqual("○", icon.text())
        self.assertIn("not connected", icon.accessibleName().casefold())

        worker = _FakePreflightWorker()
        with patch.object(main_window_module, "PreflightWorker", return_value=worker):
            window._start_preflight()
        self.assertEqual("checking", window._connection_state)
        self.assertEqual("◌", icon.text())
        self.assertIn("checking", icon.accessibleName().casefold())

        window._preflight_checked({"connected": True})
        self.assertEqual("connected", window._connection_state)
        self.assertEqual("●", icon.text())
        self.assertIn("connected", icon.accessibleName().casefold())
        window._finish_activity("preflight")

        with patch.object(main_window_module.QMessageBox, "warning"):
            window._preflight_error("SDK unavailable")
        self.assertEqual("unavailable", window._connection_state)
        self.assertEqual("✕", icon.text())
        self.assertIn("unavailable", icon.accessibleName().casefold())

        retry_worker = _FakePreflightWorker()
        with patch.object(main_window_module, "PreflightWorker", return_value=retry_worker):
            window._start_preflight()
        self.assertEqual("checking", window._connection_state)
        self.assertEqual("◌", icon.text())
        self.assertIn("checking", icon.accessibleName().casefold())

    def test_advanced_strips_have_compact_default_visibility(self):
        window = self.window
        candidate_toggle = window.findChild(QToolButton, "candidateAdvancedToggle")
        candidate_panel = window.findChild(QWidget, "candidateAdvancedPanel")
        overlay_toggle = window.findChild(QToolButton, "overlayAdvancedToggle")
        overlay_panel = window.findChild(QWidget, "overlayAdvancedPanel")
        self.assertIsNotNone(candidate_toggle)
        self.assertIsNotNone(candidate_panel)
        self.assertIsNotNone(overlay_toggle)
        self.assertIsNotNone(overlay_panel)

        # Candidate limits are hidden until the strip is opened, but the strip
        # and its explanatory sentence stay visible.
        self.assertFalse(candidate_toggle.isChecked())
        self.assertEqual("Show ▸", candidate_toggle.text())
        self.assertTrue(candidate_panel.isHidden())
        summaries = [
            label for label in window.findChildren(QLabel)
            if label.text() == "Detection limits are hidden until Advanced Options is opened."
        ]
        self.assertEqual(1, len(summaries))
        self.assertFalse(summaries[0].isHidden())

        # Overlay shows its primary controls and hides only the rare ones.
        self.assertFalse(overlay_toggle.isChecked())
        self.assertEqual("Show ▸", overlay_toggle.text())
        self.assertTrue(overlay_panel.isHidden())
        primary = window.findChild(QWidget, "overlayPrimaryGrid")
        self.assertIsNotNone(primary)
        self.assertFalse(primary.isHidden())

        # Race start is open by default, and the diagnostic note stays visible.
        self.assertTrue(window.race_start_section.toggle.isChecked())
        self.assertFalse(window.race_start_section.content.isHidden())
        note = window.findChild(QLabel, "nativeOnlyNote")
        self.assertFalse(note.isHidden())

    def test_overlay_primary_grid_has_exact_labels_and_two_columns(self):
        window = self.window
        primary = window.findChild(QWidget, "overlayPrimaryGrid")
        self.assertIsNotNone(primary)
        grid = primary.layout()
        self.assertIsInstance(grid, QGridLayout)
        self.assertEqual(2, grid.columnCount())

        labels = sorted(label.text() for label in primary.findChildren(QLabel))
        self.assertEqual(
            ["Detected: —", "Intro length:", "Leaderboard rows:", "Video title"], labels
        )
        self.assertEqual(
            "Create the Final video with Overlays", window.overlay_enabled.text()
        )
        self.assertEqual(
            "Burn in standings (inside selected clips)", window.leaderboard_enabled.text()
        )
        self.assertIn("Final video", window.overlay_enabled.text())
        self.assertIn("Overlays", window.overlay_enabled.text())
        self.assertIn("Native-only mode (diagnostic)", window.overlay_enabled.toolTip())

        # None of the advanced controls leak into the primary grid.
        advanced_widgets = (
            window.broll_enabled, window.broll_camera_group, window.overlay_font_family,
            window.font_dir_btn, window.overlay_time_offset, window.overlay_width,
        )
        self.assertFalse(any(widget in primary.findChildren(QWidget) for widget in advanced_widgets))
        self.assertEqual("Fallback width", window.overlay_width.accessibleName())
        self.assertEqual("Fallback height", window.overlay_height.accessibleName())
        self.assertEqual("Fallback FPS", window.overlay_fps.accessibleName())

    def test_advanced_toggles_show_and_hide_their_panels(self):
        window = self.window
        for toggle_name, panel_name in (
            ("candidateAdvancedToggle", "candidateAdvancedPanel"),
            ("overlayAdvancedToggle", "overlayAdvancedPanel"),
        ):
            with self.subTest(toggle=toggle_name):
                toggle = window.findChild(QToolButton, toggle_name)
                panel = window.findChild(QWidget, panel_name)
                self.assertTrue(panel.isHidden())
                self.assertEqual("Show ▸", toggle.text())

                toggle.click()
                self.assertTrue(toggle.isChecked())
                self.assertEqual("Hide ▾", toggle.text())
                self.assertFalse(panel.isHidden())

                toggle.click()
                self.assertFalse(toggle.isChecked())
                self.assertEqual("Show ▸", toggle.text())
                self.assertTrue(panel.isHidden())

        summary = [
            label for label in window.findChildren(QLabel)
            if label.text() == "Detection limits are hidden until Advanced Options is opened."
        ]
        self.assertFalse(summary[0].isHidden())

    def test_advanced_toggles_persist_immediately_and_restore_on_reopen(self):
        window = self.window
        candidate_toggle = window.findChild(QToolButton, "candidateAdvancedToggle")
        overlay_toggle = window.findChild(QToolButton, "overlayAdvancedToggle")
        candidate_toggle.click()
        overlay_toggle.click()

        loaded = window.settings_store.load()
        self.assertTrue(loaded.candidate_advanced_expanded)
        self.assertTrue(loaded.overlay_advanced_expanded)

        candidate_toggle.click()
        loaded = window.settings_store.load()
        self.assertFalse(loaded.candidate_advanced_expanded)
        self.assertTrue(loaded.overlay_advanced_expanded)
        # An ordinary autosave still carries both view-state fields.
        window.intro_seconds.setValue(9.0)
        loaded = window.settings_store.load()
        self.assertEqual(9.0, loaded.intro_seconds)
        self.assertFalse(loaded.candidate_advanced_expanded)
        self.assertTrue(loaded.overlay_advanced_expanded)

        with patch.object(main_window_module.QTimer, "singleShot"):
            reopened = MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)

        reopened_candidate = reopened.findChild(QToolButton, "candidateAdvancedToggle")
        reopened_overlay = reopened.findChild(QToolButton, "overlayAdvancedToggle")
        self.assertFalse(reopened_candidate.isChecked())
        self.assertEqual("Show ▸", reopened_candidate.text())
        self.assertTrue(reopened.findChild(QWidget, "candidateAdvancedPanel").isHidden())
        self.assertTrue(reopened_overlay.isChecked())
        self.assertEqual("Hide ▾", reopened_overlay.text())
        self.assertFalse(reopened.findChild(QWidget, "overlayAdvancedPanel").isHidden())

    def test_advanced_toggles_stay_enabled_and_persist_during_a_recording_run(self):
        window = self.window
        ordinary = (
            window.pre, window.output, window.overlay_enabled, window.chk_marker,
        )
        toggles = (
            window.findChild(QToolButton, "candidateAdvancedToggle"),
            window.findChild(QToolButton, "overlayAdvancedToggle"),
        )
        self.assertTrue(all(widget.isEnabled() for widget in ordinary + toggles))
        saved_pre = window.settings_store.load().pre_roll

        window._begin_activity("record")
        try:
            self.assertFalse(any(widget.isEnabled() for widget in ordinary))
            self.assertTrue(all(widget.isEnabled() for widget in toggles))
            # A programmatic edit to a locked setting must not be persisted by
            # the narrow view-state save path.
            window.pre.setValue(11.0)
            for toggle in toggles:
                toggle.click()

            loaded = window.settings_store.load()
            self.assertTrue(loaded.candidate_advanced_expanded)
            self.assertTrue(loaded.overlay_advanced_expanded)
            self.assertEqual(saved_pre, loaded.pre_roll)
        finally:
            window._finish_activity("record")

        self.assertTrue(all(widget.isEnabled() for widget in ordinary))
        self.assertTrue(all(widget.isEnabled() for widget in toggles))

    def test_progress_and_status_log_span_full_width_beneath_review_table(self):
        window = self.window
        progress = window.findChild(QProgressBar, "progressBar")
        status_log = window.findChild(QTextEdit, "statusLog")
        self.assertIs(progress, window.progress)
        self.assertIs(status_log, window.log)

        # A single full-width host holds the block beneath the review table.
        strip = window.findChild(QWidget, "statusStrip")
        self.assertIsNotNone(strip)
        root_layout, root_widgets = self._root_layout_and_widgets(window)
        self.assertIsInstance(root_layout, QVBoxLayout)
        strip_layout = strip.layout()
        self.assertIsInstance(strip_layout, QVBoxLayout)
        self.assertEqual(0, strip_layout.contentsMargins().left())
        self.assertEqual(0, strip_layout.contentsMargins().right())
        self.assertLess(root_widgets.index(window.table), root_widgets.index(strip))

        # Stable names and visible headings make the block's width observable.
        strip_widgets = [
            strip_layout.itemAt(index).widget() for index in range(strip_layout.count())
        ]
        self.assertEqual(
            ["progressLabel", "progressBar", "statusLogLabel", "statusLog"],
            [widget.objectName() for widget in strip_widgets],
        )
        self.assertEqual(["Progress", "Status log"], [
            widget.text() for widget in strip.findChildren(QLabel)
        ])
        for widget in strip_widgets:
            self.assertFalse(widget.isHidden())

        # The preserved size/stretch constraints still hold.
        self.assertEqual(220, window.table.minimumHeight())
        self.assertEqual(90, status_log.minimumHeight())
        self.assertEqual(150, status_log.maximumHeight())
        self.assertEqual(
            QHeaderView.ResizeMode.Stretch,
            window.table.horizontalHeader().sectionResizeMode(7),
        )

        # After showing at the composed size, every sibling fills the same
        # full width: review table, strip host, progress bar and status log.
        window.resize(1600, 1000)
        window.show()
        self.app.processEvents()
        self.app.processEvents()
        self.assertEqual(window.table.width(), strip.width())
        self.assertEqual(strip.width(), progress.width())
        self.assertEqual(progress.width(), status_log.width())
        self.assertGreater(progress.width(), 0)

    def test_layout_is_composed_for_large_window_and_usable_when_narrow(self):
        window = self.window
        self.assertIsNone(window.findChild(QTabWidget))
        self.assertEqual(
            [],
            [
                scroll for scroll in window.findChildren(QScrollArea)
                if scroll.objectName() != "driversScrollArea"
            ],
        )
        note = window.findChild(QLabel, "nativeOnlyNote")
        for width, height in ((1600, 1000), (1240, 860)):
            with self.subTest(size=f"{width}x{height}"):
                window.resize(width, height)
                window.show()
                self.app.processEvents()
                self.app.processEvents()

                self.assertFalse(note.isHidden())
                self.assertGreater(note.height(), 0)
                for control in (
                    window.preflight_btn, window.scan_btn, window.hints_btn,
                    window.jump_btn, window.record_btn, window.stop_btn,
                    window.table, window.progress, window.log,
                ):
                    name = control.objectName() or control.metaObject().className()
                    with self.subTest(control=name):
                        self.assertFalse(control.isHidden())
                        self.assertGreater(control.width(), 0)
                        self.assertGreater(control.height(), 0)
                self.assertGreaterEqual(window.table.height(), 220)
                self.assertGreaterEqual(window.log.height(), 90)
                self.assertLessEqual(window.log.height(), 150)

    def test_readme_workflow_describes_full_width_progress_and_status_log(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(
            encoding="utf-8"
        )
        workflow = readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        workflow = workflow.casefold()
        self.assertIn("full-width progress", workflow)
        self.assertIn("full-width status log", workflow)

    def test_layout_constraints_keep_table_log_and_native_note_intact(self):
        window = self.window
        self.assertIsNone(window.findChild(QTabWidget))
        self.assertEqual(
            [],
            [
                scroll for scroll in window.findChildren(QScrollArea)
                if scroll.objectName() != "driversScrollArea"
            ],
        )
        grid_host = window.findChild(QWidget, "settingsGrid")
        self.assertEqual(2, grid_host.layout().columnCount())
        self.assertEqual(220, window.table.minimumHeight())
        self.assertEqual(90, window.log.minimumHeight())
        self.assertEqual(150, window.log.maximumHeight())
        self.assertEqual(
            QHeaderView.ResizeMode.Stretch,
            window.table.horizontalHeader().sectionResizeMode(7),
        )
        headers = [
            window.table.horizontalHeaderItem(column).text()
            for column in range(window.table.columnCount())
        ]
        self.assertEqual("Evidence", headers[7])

        note = window.findChild(QLabel, "nativeOnlyNote")
        self.assertFalse(note.isHidden())
        self.assertIs(window.centralWidget(), note.parent())
        self.assertNotIn(note, window.overlay_section.findChildren(QLabel))
        self.assertEqual(
            "Native-only mode (diagnostic): produces Native clips and a Combined video "
            "with no Final video.",
            note.text(),
        )

        filters = window.findChild(QGroupBox, "reviewFilters")
        self.assertIsNotNone(filters)
        self.assertEqual("Review filters — included Event types", filters.title())
        count = window.findChild(QLabel, "filterCount")
        self.assertIsNotNone(count)
        toolbar = window.findChild(QWidget, "reviewToolbar")
        panel = window.findChild(QWidget, "eventTypesPanel")
        self.assertIs(count.parent(), toolbar)
        self.assertIn(filters, panel.findChildren(QGroupBox))
        _, root_widgets = self._root_layout_and_widgets(window)
        strip = window.findChild(QWidget, "statusStrip")
        for before, after in (
            (grid_host, note),
            (note, toolbar),
            (toolbar, panel),
            (panel, window.table),
            (window.table, strip),
        ):
            with self.subTest(before=before.objectName(), after=after.objectName()):
                self.assertLess(root_widgets.index(before), root_widgets.index(after))
        self.assertIs(window.progress.parent(), strip)
        self.assertIs(window.log.parent(), strip)


class DriverInventoryTests(unittest.TestCase):
    """Offscreen GUI tests for the replay's driver inventory (ticket #57)."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    class _FakeSDK:
        """The existing fake SDK gateway: DriverInfo comes from iRacing's SDK."""

        latest = None

        def __init__(self):
            type(self).latest = self
            self.is_connected = True

        def startup(self):
            return True

        def shutdown(self):
            return None

        def __getitem__(self, key):
            return self.values[key]

    def setUp(self):
        type(self)._FakeSDK.values = {
            "ReplayFrameNum": 120,
            "ReplayFrameNumEnd": 480,
            "ReplaySessionNum": 2,
            "DriverInfo": {
                "Drivers": [
                    {"CarIdx": 0, "UserName": "Alice"},
                    {"CarIdx": 3, "DisplayName": "Bob"},
                    {"CarIdx": 7, "UserName": "Carol"},
                ]
            },
        }
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        appdata_patch = patch.dict(os.environ, {"APPDATA": self._tmp.name})
        appdata_patch.start()
        self.addCleanup(appdata_patch.stop)
        gateway = IRacingGateway(
            sdk_factory=self._FakeSDK, irsdk_module=SimpleNamespace()
        )
        gateway_patch = patch.object(
            main_window_module, "IRacingGateway", return_value=gateway
        )
        gateway_patch.start()
        self.addCleanup(gateway_patch.stop)
        self.window = self._make_window()

    def _make_window(self):
        """Construct a window without starting preflight (settings already seeded)."""

        with patch.object(main_window_module.QTimer, "singleShot"):
            window = MainWindow()
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        return window

    def test_replay_loaded_before_any_scan_lists_every_reported_driver_included(self):
        self.window._preflight_checked({"connected": True, "replay_loaded": True})

        options = self.window.findChildren(QCheckBox, "driverOption")
        self.assertEqual(["Alice", "Bob", "Carol"], [box.text() for box in options])
        self.assertTrue(all(box.isChecked() for box in options))
        self.assertTrue(self.window.findChild(QLabel, "driversEmpty").isHidden())
        self.assertEqual(
            "Drivers (3 of 3 included)",
            self.window.findChild(QToolButton, "driversToggle").text(),
        )

    def test_saved_exclusion_applies_only_to_the_same_car_index_and_name(self):
        SettingsStore().save(AppSettings(excluded_drivers=[
            {"car_idx": 3, "driver_name": "Bob"},
            # Same car index 7, different reported name: must not exclude Carol.
            {"car_idx": 7, "driver_name": "Someone else"},
        ]))
        window = self._make_window()
        window._preflight_checked({"connected": True, "replay_loaded": True})

        options = {
            box.text(): box
            for box in window.findChildren(QCheckBox, "driverOption")
        }
        self.assertFalse(options["Bob"].isChecked())
        self.assertTrue(options["Alice"].isChecked())
        self.assertTrue(options["Carol"].isChecked())

    def test_refresh_keeps_exclusions_and_drops_stale_car_index_names(self):
        SettingsStore().save(AppSettings(excluded_drivers=[
            {"car_idx": 3, "driver_name": "Bob"},
        ]))
        window = self._make_window()
        report = {"connected": True, "replay_loaded": True}

        window._preflight_checked(report)
        window._preflight_checked(report)  # reconnect to the same replay
        options = {
            box.text(): box
            for box in window.findChildren(QCheckBox, "driverOption")
        }
        self.assertFalse(options["Bob"].isChecked())

        # Another replay reuses car index 3 for a different driver and moves Bob.
        type(self)._FakeSDK.values["DriverInfo"]["Drivers"] = [
            {"CarIdx": 0, "UserName": "Alice"},
            {"CarIdx": 3, "DisplayName": "Dave"},
            {"CarIdx": 5, "UserName": "Bob"},
            {"CarIdx": 9, "UserName": "Eve"},
        ]
        window._preflight_checked(report)
        options = {
            box.text(): box
            for box in window.findChildren(QCheckBox, "driverOption")
        }
        self.assertEqual(
            ["Alice", "Bob", "Dave", "Eve"],
            sorted(options),
        )
        self.assertTrue(all(box.isChecked() for box in options.values()))

    def test_saved_settings_are_authoritative_after_a_later_refresh(self):
        store = SettingsStore()
        store.save(AppSettings(excluded_drivers=[
            {"car_idx": 3, "driver_name": "Bob"},
        ]))
        window = self._make_window()
        report = {"connected": True, "replay_loaded": True}

        window._preflight_checked(report)
        self.assertFalse(next(
            box for box in window.findChildren(QCheckBox, "driverOption")
            if box.text() == "Bob"
        ).isChecked())

        store.save(AppSettings(excluded_drivers=[]))
        window._apply_settings(store.load())
        window._preflight_checked(report)
        self.assertTrue(next(
            box for box in window.findChildren(QCheckBox, "driverOption")
            if box.text() == "Bob"
        ).isChecked())

    def test_discovering_events_never_adds_drivers_to_the_inventory(self):
        window = self.window
        window._preflight_checked({"connected": True, "replay_loaded": True})
        before = [
            box.text() for box in window.findChildren(QCheckBox, "driverOption")
        ]

        window._add_event(EventTableTests._marker(
            car_idx=99, driver_name="Zed", driver_names=["Zed"]
        ))
        window._add_event(EventTableTests._marker(
            car_idx=7, car_idx_b=55, driver_name="Carol",
            driver_names=["Carol", "Unknown driver"],
        ))

        self.assertEqual(before, [
            box.text() for box in window.findChildren(QCheckBox, "driverOption")
        ])

    def test_empty_state_shown_without_replay_or_driver_information(self):
        window = self.window
        empty = window.findChild(QLabel, "driversEmpty")
        self.assertIsNotNone(empty)
        self.assertFalse(empty.isHidden())
        self.assertIn("No replay drivers", empty.text())
        self.assertEqual([], window.findChildren(QCheckBox, "driverOption"))

        window._preflight_checked({"connected": True, "replay_loaded": False})
        self.assertFalse(empty.isHidden())
        self.assertEqual([], window.findChildren(QCheckBox, "driverOption"))

        type(self)._FakeSDK.values.pop("DriverInfo")
        window._preflight_checked({"connected": True, "replay_loaded": True})
        self.assertFalse(empty.isHidden())
        self.assertEqual([], window.findChildren(QCheckBox, "driverOption"))

    def test_drivers_drawer_hosts_bounded_scrollable_controls(self):
        window = self.window
        panel = window.findChild(QWidget, "driversPanel")
        inventory = window.findChild(QGroupBox, "driverInventory")
        search = window.findChild(QLineEdit, "driversSearch")
        all_button = window.findChild(QPushButton, "driversSelectAll")
        none_button = window.findChild(QPushButton, "driversSelectNone")
        count = window.findChild(QLabel, "driversCount")
        scroll = window.findChild(QScrollArea, "driversScrollArea")
        empty = window.findChild(QLabel, "driversEmpty")
        for widget in (inventory, search, all_button, none_button, count, scroll, empty):
            self.assertIsNotNone(widget)

        descendants = panel.findChildren(QWidget)
        for widget in (inventory, search, all_button, none_button, count, scroll, empty):
            self.assertIn(widget, descendants)
        self.assertNotIn(
            inventory,
            window.findChild(QWidget, "eventTypesPanel").findChildren(QWidget),
        )

        self.assertIn("No replay drivers", empty.text())
        self.assertFalse(empty.isHidden())
        self.assertTrue(scroll.widgetResizable())
        self.assertGreater(scroll.maximumHeight(), 0)
        self.assertLessEqual(scroll.maximumHeight(), 280)
        self.assertEqual(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded, scroll.verticalScrollBarPolicy()
        )
        self.assertEqual(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff, scroll.horizontalScrollBarPolicy()
        )
        for widget in (search, all_button, none_button):
            self.assertNotEqual(Qt.FocusPolicy.NoFocus, widget.focusPolicy())

    def test_search_narrows_options_while_bulk_actions_and_count_use_full_list(self):
        type(self)._FakeSDK.values["DriverInfo"]["Drivers"] = [
            {"CarIdx": index, "UserName": f"Driver {index:02d}"}
            for index in range(40)
        ]
        window = self.window
        window._preflight_checked({"connected": True, "replay_loaded": True})
        window.findChild(QToolButton, "driversToggle").click()
        window.resize(1240, 860)
        window.show()
        self.app.processEvents()
        self.app.processEvents()

        options = window.findChildren(QCheckBox, "driverOption")
        scroll = window.findChild(QScrollArea, "driversScrollArea")
        count = window.findChild(QLabel, "driversCount")
        toggle = window.findChild(QToolButton, "driversToggle")
        self.assertEqual(40, len(options))
        self.assertLessEqual(scroll.height(), scroll.maximumHeight())
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        self.assertGreaterEqual(window.table.height(), 220)
        self.assertEqual("40 of 40 included", count.text())
        self.assertEqual("Drivers (40 of 40 included)", toggle.text())

        search = window.findChild(QLineEdit, "driversSearch")
        search.setText("driver 07")
        self.assertEqual(
            ["Driver 07"], [box.text() for box in options if box.isVisible()]
        )
        self.assertEqual("40 of 40 included", count.text())

        window.findChild(QPushButton, "driversSelectNone").click()
        self.assertFalse(any(box.isChecked() for box in options))
        self.assertEqual("0 of 40 included", count.text())
        self.assertEqual("Drivers (0 of 40 included)", toggle.text())
        self.assertEqual(
            list(range(40)),
            [
                entry["car_idx"]
                for entry in window.settings_store.load().excluded_drivers
            ],
        )

        window.findChild(QPushButton, "driversSelectAll").click()
        self.assertTrue(all(box.isChecked() for box in options))
        self.assertEqual("40 of 40 included", count.text())
        self.assertEqual([], window.settings_store.load().excluded_drivers)

    def test_options_expose_accessible_names_and_checked_state_and_lock_on_record(self):
        window = self.window
        window._preflight_checked({"connected": True, "replay_loaded": True})
        toggle = window.findChild(QToolButton, "driversToggle")
        toggle.click()
        options = {
            box.accessibleName(): box
            for box in window.findChildren(QCheckBox, "driverOption")
        }
        self.assertEqual(["Alice", "Bob", "Carol"], sorted(options))
        for name, box in options.items():
            self.assertEqual(name, box.text())
            interface = QAccessible.queryAccessibleInterface(box)
            self.assertEqual(name, interface.text(QAccessible.Text.Name))
            self.assertTrue(interface.state().checkable)
            self.assertTrue(bool(interface.state().checked))

        options["Bob"].setChecked(False)
        interface = QAccessible.queryAccessibleInterface(options["Bob"])
        self.assertFalse(bool(interface.state().checked))
        self.assertEqual("Drivers (2 of 3 included)", toggle.text())
        self.assertEqual(
            [{"car_idx": 3, "driver_name": "Bob"}],
            window.settings_store.load().excluded_drivers,
        )

        controls = (
            window.findChild(QLineEdit, "driversSearch"),
            window.findChild(QPushButton, "driversSelectAll"),
            window.findChild(QPushButton, "driversSelectNone"),
            *options.values(),
        )
        window._begin_activity("record")
        try:
            self.assertTrue(all(not control.isEnabled() for control in controls))
            self.assertTrue(toggle.isEnabled())
        finally:
            window._finish_activity("record")
        self.assertTrue(all(control.isEnabled() for control in controls))


class DriverInclusionTests(unittest.TestCase):
    """Offscreen GUI tests for the shared inclusion predicate (ticket #58)."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    class _FakeSDK:
        """The existing fake SDK gateway: driver names come from iRacing's SDK."""

        latest = None

        def __init__(self):
            type(self).latest = self
            self.is_connected = True

        def startup(self):
            return True

        def shutdown(self):
            return None

        def __getitem__(self, key):
            return self.values[key]

    def setUp(self):
        type(self)._FakeSDK.values = {
            "ReplayFrameNum": 120,
            "ReplayFrameNumEnd": 480,
            "ReplaySessionNum": 2,
            "DriverInfo": {
                "Drivers": [
                    {"CarIdx": 0, "UserName": "Alice"},
                    {"CarIdx": 3, "DisplayName": "Bob"},
                    {"CarIdx": 7, "UserName": "Carol"},
                ]
            },
        }
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        appdata_patch = patch.dict(os.environ, {"APPDATA": self._tmp.name})
        appdata_patch.start()
        self.addCleanup(appdata_patch.stop)
        gateway = IRacingGateway(
            sdk_factory=self._FakeSDK, irsdk_module=SimpleNamespace()
        )
        gateway_patch = patch.object(
            main_window_module, "IRacingGateway", return_value=gateway
        )
        gateway_patch.start()
        self.addCleanup(gateway_patch.stop)
        self.window = self._make_window()
        self.window._preflight_checked(self._report())

    @staticmethod
    def _report():
        return {
            "connected": True,
            "replay_loaded": True,
            "session_num": 2,
            "sessions": [
                {"num": 2, "session_type": "Race", "session_name": "Race", "label": "Race (S2)"}
            ],
        }

    def _make_window(self):
        """Construct a window without starting preflight (settings already seeded)."""

        with patch.object(main_window_module.QTimer, "singleShot"):
            window = MainWindow()
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        return window

    def _driver_box(self, name, window=None):
        window = window or self.window
        return next(
            box for box in window.findChildren(QCheckBox, "driverOption")
            if box.text() == name
        )

    def _scan_events(self, events, window=None):
        """Drive discovery through the fake replay-marker scanner GUI seam."""

        window = window or self.window
        scanners = []

        def scan_factory(*args, **kwargs):
            scanner = _FakeReplayMarkerScan(*args, **kwargs)
            scanners.append(scanner)
            return scanner

        with patch.object(main_window_module, "ReplayMarkerScan", scan_factory):
            window._start_official_scan()
            for event in events:
                scanners[0].marker_found.emit(event)
            scanners[0].completed.emit(ReplayMarkerScanResult(STOP_END_OF_TAPE, (2,)))
        return scanners[0]

    @staticmethod
    def _multi_driver_event(**overrides):
        values = dict(
            time=10.0, frame=600, session_num=2,
            car_idx=0, car_idx_b=3, driver_name="Alice",
            driver_names=["Alice", "Bob"],
        )
        values.update(overrides)
        return EventTableTests._marker(**values)

    @staticmethod
    def _race_start_event(**overrides):
        values = dict(
            time=1.0, frame=100, session_num=2, kind="Race start",
            source="Race start detector", car_idx=None, driver_name="",
        )
        values.update(overrides)
        return EventTableTests._marker(**values)

    def test_multi_driver_event_included_while_any_driver_selected(self):
        window = self.window
        multi = self._multi_driver_event()
        race_start = self._race_start_event()
        driverless = EventTableTests._marker(
            frame=300, time=3.0, session_num=2, car_idx=None, driver_name=""
        )
        self._scan_events([race_start, driverless, multi])
        self.assertEqual(3, window.table.rowCount())

        self._driver_box("Bob").setChecked(False)
        self.assertTrue(multi.include)
        self.assertTrue(window.table.cellWidget(
            window._row_by_event_id[multi.event_id], 0
        ).isChecked())

        self._driver_box("Alice").setChecked(False)
        multi_row = window._row_by_event_id[multi.event_id]
        self.assertFalse(multi.include)
        self.assertFalse(window.table.cellWidget(multi_row, 0).isChecked())
        self.assertTrue(window.table.cellWidget(multi_row, 0).property("excluded"))
        self.assertFalse(window.table.isRowHidden(multi_row))
        self.assertEqual(3, window.table.rowCount())
        self.assertEqual("2 of 3 Events included", window.filter_count.text())

        for driverless_event in (race_start, driverless):
            with self.subTest(event=driverless_event.kind):
                row = window._row_by_event_id[driverless_event.event_id]
                self.assertTrue(driverless_event.include)
                self.assertTrue(window.table.cellWidget(row, 0).isChecked())
                self.assertFalse(window.table.cellWidget(row, 0).property("excluded"))
                self.assertFalse(window.table.isRowHidden(row))

    def test_event_type_and_driver_filters_combine_with_and(self):
        window = self.window
        self._driver_box("Bob").setChecked(False)
        event = self._multi_driver_event()
        self._scan_events([event])
        row = window._row_by_event_id[event.event_id]

        def state():
            checkbox = window.table.cellWidget(row, 0)
            return (
                event.include,
                checkbox.isChecked(),
                bool(checkbox.property("excluded")),
            )

        self.assertEqual((True, True, False), state())  # Alice is still selected

        window.chk_marker.setChecked(False)
        self.assertEqual((False, False, True), state())
        window.chk_marker.setChecked(True)
        self.assertEqual((True, True, False), state())

        self._driver_box("Alice").setChecked(False)
        self.assertEqual((False, False, True), state())
        window.chk_marker.setChecked(False)
        window.chk_marker.setChecked(True)
        self.assertEqual((False, False, True), state())  # type ON cannot revive it

        self._driver_box("Alice").setChecked(True)
        self.assertEqual((True, True, False), state())
        window.chk_marker.setChecked(False)
        self.assertEqual((False, False, True), state())
        window.chk_marker.setChecked(True)
        self.assertEqual((True, True, False), state())

    def test_new_events_inherit_current_driver_selection(self):
        window = self.window
        first = self._multi_driver_event()
        self._scan_events([first])
        self.assertTrue(first.include)

        self._driver_box("Alice").setChecked(False)
        self._driver_box("Bob").setChecked(False)
        self.assertFalse(first.include)

        later = self._multi_driver_event(frame=700, time=11.0)
        self._scan_events([later])
        self.assertFalse(later.include)
        row = window._row_by_event_id[later.event_id]
        checkbox = window.table.cellWidget(row, 0)
        self.assertFalse(checkbox.isChecked())
        self.assertTrue(checkbox.property("excluded"))
        self.assertFalse(window.table.isRowHidden(row))
        self.assertEqual(2, window.table.rowCount())
        self.assertEqual("0 of 2 Events included", window.filter_count.text())

        # A driverless Event discovered after the exclusions is governed by
        # its Event type alone.
        race_start = self._race_start_event(frame=800, time=12.0)
        self._scan_events([race_start])
        self.assertTrue(race_start.include)
        self.assertEqual("1 of 3 Events included", window.filter_count.text())

    def test_driver_toggle_changes_only_include_emphasis_and_record_gating(self):
        window = self.window
        event = self._multi_driver_event()
        self._scan_events([event])
        row = window._row_by_event_id[event.event_id]
        # User-owned Drivers edit: the editable cell is never a driver key.
        window.table.item(row, 3).setText("Alice, Bob, Carol")
        self.assertTrue(event.drivers_edited)
        event.recording_status = "Recorded"
        window._refresh_event_row(event)
        identity = event.event_id
        provenance = event.provenance
        severity = event.severity
        status = event.recording_status

        self._driver_box("Bob").setChecked(False)
        self.assertTrue(event.include)  # Alice is still selected
        self._driver_box("Alice").setChecked(False)
        self.assertFalse(event.include)
        checkbox = window.table.cellWidget(row, 0)
        self.assertFalse(checkbox.isChecked())
        self.assertTrue(checkbox.property("excluded"))
        self.assertFalse(window.table.isRowHidden(row))
        self.assertEqual(1, window.table.rowCount())

        self.assertEqual(identity, event.event_id)
        self.assertEqual(0, event.car_idx)
        self.assertEqual(3, event.car_idx_b)
        self.assertEqual(["Alice", "Bob", "Carol"], event.driver_names)
        self.assertEqual("Alice, Bob, Carol", window.table.item(row, 3).text())
        self.assertTrue(event.drivers_edited)
        self.assertEqual(provenance, event.provenance)
        self.assertEqual(severity, event.severity)
        self.assertEqual(status, event.recording_status)
        self.assertEqual("Recorded", window.table.item(row, 8).text())
        self.assertEqual("0 of 1 Events included", window.filter_count.text())
        self.assertFalse(window.record_btn.isEnabled())

        self._driver_box("Alice").setChecked(True)
        self.assertTrue(event.include)
        self.assertTrue(window.record_btn.isEnabled())
        recorder_calls = []

        class CapturingRecorder(_FakeRecorder):
            def __init__(self, events, *args, **kwargs):
                recorder_calls.append(events)
                super().__init__(*args, **kwargs)

        with patch.object(main_window_module, "NativeRecorder", CapturingRecorder):
            window._start_recording()
        try:
            self.assertEqual([event], recorder_calls[0])
        finally:
            window._finish_activity("record")

    def test_exclusions_persist_and_restore_in_a_fresh_window(self):
        window = self.window
        self._driver_box("Bob").setChecked(False)
        self._driver_box("Alice").setChecked(False)
        self.assertEqual([
            {"car_idx": 0, "driver_name": "Alice"},
            {"car_idx": 3, "driver_name": "Bob"},
        ], SettingsStore().load().excluded_drivers)

        fresh = self._make_window()
        fresh._preflight_checked(self._report())
        options = {
            box.text(): box
            for box in fresh.findChildren(QCheckBox, "driverOption")
        }
        self.assertFalse(options["Alice"].isChecked())
        self.assertFalse(options["Bob"].isChecked())
        self.assertTrue(options["Carol"].isChecked())
        self.assertEqual(
            "Drivers (1 of 3 included)",
            fresh.findChild(QToolButton, "driversToggle").text(),
        )

        multi = self._multi_driver_event()
        race_start = self._race_start_event()
        self._scan_events([race_start, multi], window=fresh)
        self.assertFalse(multi.include)
        self.assertTrue(race_start.include)
        self.assertEqual("1 of 2 Events included", fresh.filter_count.text())

    def test_preflight_refresh_re_decides_include_on_existing_events(self):
        SettingsStore().save(AppSettings(excluded_drivers=[
            {"car_idx": 3, "driver_name": "Bob"},
        ]))
        window = self._make_window()
        report = self._report()
        window._preflight_checked(report)
        event = EventTableTests._marker(
            frame=600, time=10.0, session_num=2,
            car_idx=3, driver_name="Bob", driver_names=["Bob"],
        )
        window._add_event(event)
        self.assertFalse(event.include)
        row = window._row_by_event_id[event.event_id]
        self.assertFalse(window.table.cellWidget(row, 0).isChecked())
        self.assertEqual("0 of 1 Events included", window.filter_count.text())

        # Reconnecting to the same replay keeps the saved exclusion on Include.
        window._preflight_checked(report)
        self.assertFalse(event.include)
        row = window._row_by_event_id[event.event_id]
        self.assertFalse(window.table.cellWidget(row, 0).isChecked())

        # A different replay reuses car index 3 for a different reported name,
        # so the saved exclusion no longer applies to this existing Event.
        type(self)._FakeSDK.values["DriverInfo"]["Drivers"] = [
            {"CarIdx": 3, "DisplayName": "Dave"},
        ]
        window._preflight_checked(report)
        self.assertTrue(event.include)
        row = window._row_by_event_id[event.event_id]
        self.assertTrue(window.table.cellWidget(row, 0).isChecked())
        self.assertEqual("1 of 1 Events included", window.filter_count.text())

    def test_toggling_one_driver_keeps_saved_exclusions_absent_from_replay(self):
        SettingsStore().save(AppSettings(excluded_drivers=[
            {"car_idx": 3, "driver_name": "Bob"},
            # Zed belongs to another replay; its saved exclusion must survive.
            {"car_idx": 99, "driver_name": "Zed"},
        ]))
        window = self._make_window()
        window._preflight_checked(self._report())
        self.assertFalse(self._driver_box("Bob", window).isChecked())

        self._driver_box("Carol", window).setChecked(False)
        exclusions = SettingsStore().load().excluded_drivers
        for excluded in (
            {"car_idx": 3, "driver_name": "Bob"},
            {"car_idx": 7, "driver_name": "Carol"},
            {"car_idx": 99, "driver_name": "Zed"},
        ):
            with self.subTest(excluded=excluded):
                self.assertIn(excluded, exclusions)

    def test_driver_options_are_locked_during_a_recording_run(self):
        window = self.window
        self._scan_events([self._multi_driver_event()])
        with patch.object(main_window_module, "NativeRecorder", _FakeRecorder):
            window._start_recording()
        try:
            alice = self._driver_box("Alice")
            self.assertFalse(alice.isEnabled())
            saved_before = SettingsStore().load().excluded_drivers

            # Even a programmatic change cannot rewrite inclusion mid-run.
            alice.setChecked(False)
            self.assertTrue(window.driver_inventory[(0, "Alice")])
            self.assertEqual(1, sum(event.include for event in window.incidents))
            self.assertEqual(saved_before, SettingsStore().load().excluded_drivers)
        finally:
            window._finish_activity("record")


if __name__ == "__main__":
    unittest.main()
