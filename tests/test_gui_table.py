import os
import tempfile
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app.core.models import Incident
from app.core.settings import AppSettings
from app.gui.main_window import MainWindow


class EventTableTests(unittest.TestCase):
    """Exercise the real table with an offscreen Qt platform."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self._tmp.name
        self.window = MainWindow()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        self._tmp.cleanup()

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

    def test_columns_show_driver_and_evidence_and_keep_event_ids(self):
        headers = [
            self.window.table.horizontalHeaderItem(column).text()
            for column in range(self.window.table.columnCount())
        ]
        self.assertEqual(
            ["Include", "Frame", "Replay time", "Drivers", "Type", "Severity", "Evidence", "Status"],
            headers,
        )

        event = self._marker()
        self.window._add_event(event)

        self.assertEqual("Alice", self.window.table.item(0, 3).text())
        self.assertEqual("Replay incident marker", self.window.table.item(0, 4).text())
        self.assertEqual("Official", self.window.table.item(0, 5).text())
        # A marker's description repeats the marker/frame, so it is not evidence.
        self.assertEqual("—", self.window.table.item(0, 6).text())
        self.assertEqual("Pending", self.window.table.item(0, 7).text())
        self.assertEqual(event.event_id, self.window.table.item(0, 1).data(Qt.ItemDataRole.UserRole))
        self.assertEqual(8, self.window.table.columnCount())

    def test_drivers_cell_seeds_names_and_is_the_only_editable_cell(self):
        event = self._marker(driver_names=["Alice", "Bob"], driver_name="Alice", car_idx_b=4)
        self.window._driver_names = {4: "Carol"}
        self.window._add_event(event)

        cell = self.window.table.item(0, 3)
        self.assertEqual("Alice, Bob, Carol", cell.text())
        self.assertTrue(cell.flags() & Qt.ItemFlag.ItemIsEditable)
        for column in (1, 2, 4, 5, 6, 7):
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
        self.assertEqual("Pending", self.window.table.item(0, 7).text())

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
        self.assertEqual("Recorded", self.window.table.item(0, 7).text())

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
        event = self._marker(severity="Official", frame=100, car_idx=1)
        self.window._add_event(event)

        # Pending default
        self.assertEqual("#61afef", self.window.table.item(0, 7).foreground().color().name())

        event.recording_status = "Recorded"
        self.window._refresh_event_row(event)
        self.assertEqual("#98c379", self.window.table.item(0, 7).foreground().color().name())

        event.recording_status = "Failed"
        self.window._refresh_event_row(event)
        self.assertEqual("#e06c75", self.window.table.item(0, 7).foreground().color().name())

    def test_severity_column_is_color_coded(self):
        self.window._add_event(self._marker(severity="Official", frame=100, car_idx=1))
        self.window._add_event(self._hint(kind="Spin", severity="Medium", frame=1000, car_idx=2))
        self.window._add_event(self._hint(kind="Off-track", severity="Low", frame=2000, car_idx=3))

        official = self.window.table.item(0, 5).foreground().color().name()
        medium = self.window.table.item(1, 5).foreground().color().name()
        low = self.window.table.item(2, 5).foreground().color().name()
        self.assertEqual("#e06c75", official)
        self.assertEqual("#e5c07b", medium)
        self.assertEqual("#61afef", low)

    def test_official_marker_and_nearby_hint_same_car_are_collapsed(self):
        marker = self._marker()
        hint = self._hint()

        self.window._add_event(marker)
        self.window._add_event(hint)

        self.assertEqual(1, self.window.table.rowCount())
        # The event already in the list (the official marker) wins.
        self.assertEqual("Replay incident marker", self.window.incidents[0].kind)
        self.assertEqual(3, self.window.incidents[0].car_idx)
        self.assertEqual("—", self.window.table.item(0, 6).text())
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

    def test_camera_picker_preserves_manual_group(self):
        self.window._set_camera_group_options(self.window.camera_group_combo, 7)
        self.assertEqual(7, self.window._camera_group_value(self.window.camera_group_combo))
        self.window._apply_camera_groups([
            {"group_num": 1, "name": "TV1"},
            {"group_num": 7, "name": "Chase"},
        ])
        self.assertEqual(7, self.window._camera_group_value(self.window.camera_group_combo))
        self.assertIn("7: Chase", self.window.camera_group_combo.currentText())

    def test_hint_evidence_shows_its_description(self):
        hint = Incident(
            time=1.0,
            kind="Spin",
            severity="Medium",
            description="High yaw rate (1.4 rad/s)",
            source="Telemetry heuristic",
        )

        self.window._add_event(hint)

        self.assertEqual("High yaw rate (1.4 rad/s)", self.window.table.item(0, 6).text())

    def test_different_cars_and_sessions_are_not_collapsed(self):
        self.window._add_event(self._marker())
        self.window._add_event(self._marker(car_idx=4, driver_name="Bob"))
        self.window._add_event(self._marker(session_num=1))

        self.assertEqual(3, self.window.table.rowCount())


if __name__ == "__main__":
    unittest.main()
