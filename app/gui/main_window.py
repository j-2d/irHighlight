from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QBrush, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.core.detector import IncidentDetector
from app.core.event_identity import provenance_label
from app.core.models import Incident, replay_order_key
from app.core.recorder import NativeRecorder
from app.core.replay_marker_scan import (
    ReplayMarkerScan,
    ReplayMarkerScanResult,
    STOP_CANCELLED,
    STOP_END_OF_TAPE,
    STOP_ERROR,
    STOP_FALLBACK_STOP,
    STOP_LIMIT_REACHED,
)
from app.core.sdk_client import (
    IRacingGateway,
    PreflightWorker,
    ReplayJumpWorker,
    TelemetryHintScanner,
)
from app.core.race_start import ManualRaceCorner, ManualRaceStart, RaceStartScanner
from app.core.settings import (
    DEFAULT_CANDIDATE_THRESHOLDS,
    AppSettings,
    SettingsStore,
    default_event_type_filters,
    default_output_dir,
    default_video_dir,
    event_type_options,
    resolve_camera_group_number,
)

HINT_SCAN_PLAYBACK_SPEED = 16
CAMERA_GROUP_NAME_ROLE = Qt.ItemDataRole.UserRole + 1
EXCLUDED_TEXT_HEX = "#6b7280"

# The GUI owns its status wording; the scan owns only the canonical stop reason.
_OFFICIAL_SCAN_STATUS = {
    STOP_END_OF_TAPE: "Replay markers ready",
    STOP_FALLBACK_STOP: "Replay markers ready",
    STOP_LIMIT_REACHED: "Replay marker limit reached",
    STOP_CANCELLED: "Scan cancelled",
    STOP_ERROR: "Replay marker scan failed",
}


class CollapsibleSection(QWidget):
    """Simple collapsible wrapper so optional sections don't consume height."""

    def __init__(self, title: str, expanded: bool = False, parent=None):
        super().__init__(parent)
        self.toggle = QToolButton(self)
        self.toggle.setText(title)
        self.toggle.setCheckable(True)
        self.toggle.setChecked(expanded)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        self.toggle.toggled.connect(self._on_toggled)

        self.content = QWidget(self)
        self.content.setVisible(expanded)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.toggle)
        layout.addWidget(self.content)

    def _on_toggled(self, expanded: bool) -> None:
        self.toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        self.content.setVisible(expanded)

    def setContentLayout(self, layout) -> None:
        self.content.setLayout(layout)


def _advanced_strip(title: str, toggle: QToolButton) -> QWidget:
    """An always-visible label plus the checkable Show/Hide control."""

    strip = QWidget()
    row = QHBoxLayout(strip)
    row.setContentsMargins(0, 0, 0, 0)
    label = QLabel(title)
    label.setWordWrap(True)
    row.addWidget(label)
    row.addStretch()
    row.addWidget(toggle)
    return strip


class StatusLabel(QLabel):
    """A QLabel that publishes its authoritative text for observers.

    PySide6's QLabel has no textChanged signal, so the hidden status label emits
    one. The title-row icon does not listen to it: it follows the explicit
    connection state set by the preflight lifecycle handlers.
    """

    textChanged = Signal(str)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.textChanged.emit(text)


def _fetch_driver_names(log=None) -> dict[int, str]:
    """Best-effort driver lookup for telemetry hints; never fail the scan."""

    gateway = None
    try:
        gateway = IRacingGateway()
        gateway.connect()
        return gateway.driver_names()
    except Exception as exc:
        if log is not None:
            try:
                log(f"Driver names unavailable: {exc}")
            except Exception:
                pass
        return {}
    finally:
        if gateway is not None:
            try:
                gateway.close()
            except Exception:
                pass


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("irHighlights")
        self.resize(1240, 860)

        self.settings_store = SettingsStore()
        self._current_settings = self.settings_store.load()
        self.detector = self._new_detector()
        self.incidents: list[Incident] = []
        self._events_by_id: dict[str, Incident] = {}
        self._row_by_event_id: dict[str, int] = {}
        self._activity: str | None = None
        self._stop_requested = False
        # Authoritative connection state for the title-row icon. Free-form
        # status text never drives the glyph, colour or accessible name.
        self._connection_state = "not_connected"
        self._record_failed = False
        self._official_markers_accepted = 0
        self._hint_scan_failed = False
        self._updating_table = False
        self._driver_names: dict[int, str] = {}
        # Driver identity is the car index plus the name iRacing reported.
        # Inclusion is kept per identity so a refresh cannot revive a saved
        # exclusion or apply one to a different driver at the same index.
        self.driver_inventory: dict[tuple[int, str], bool] = {}
        self._driver_option_widgets: dict[tuple[int, str], QCheckBox] = {}
        # Programmatic widget updates in _apply_settings must not be saved.
        self._loading_settings = False
        self._save_error_reported = False

        self.preflight_worker: PreflightWorker | None = None
        self.scanner: ReplayMarkerScan | None = None
        self.hint_scanner: TelemetryHintScanner | None = None
        self.race_start_scanner: RaceStartScanner | None = None
        self.jump_worker: ReplayJumpWorker | None = None
        self.recorder: NativeRecorder | None = None
        self._manual_race_start: ManualRaceStart | None = None
        self._manual_race_corner: ManualRaceCorner | None = None

        self._build_ui()
        self._apply_settings(self._current_settings)
        self._update_controls()
        QTimer.singleShot(0, self._start_preflight)

    def _new_detector(self, driver_names: dict[int, str] | None = None) -> IncidentDetector:
        """Build a Candidate detector from the current Candidate thresholds."""

        return IncidentDetector(
            driver_names=driver_names,
            thresholds=self._current_settings.candidate_thresholds,
        )

    def _saved_driver_exclusions(self) -> set[tuple[int, str]]:
        """Only car-index/name pairs saved as exclusions affect inclusion."""

        excluded: set[tuple[int, str]] = set()
        for entry in getattr(self._current_settings, "excluded_drivers", []):
            if not isinstance(entry, dict):
                continue
            name = entry.get("driver_name")
            if not isinstance(name, str) or not name.strip():
                continue
            try:
                car_index = int(entry.get("car_idx"))
            except (TypeError, ValueError):
                continue
            excluded.add((car_index, name))
        return excluded

    def _refresh_driver_inventory(self, driver_names: dict[int, str] | None) -> None:
        """Rebuild the driver list from the replay, never from Events."""

        excluded = self._saved_driver_exclusions()
        inventory: dict[tuple[int, str], bool] = {}
        for car_index, name in sorted(
            (driver_names or {}).items(),
            key=lambda item: (str(item[1]).casefold(), item[0]),
        ):
            if not isinstance(name, str) or not name.strip():
                continue
            key = (int(car_index), name)
            # Only exclusions are saved, so they are the source of truth on
            # every refresh. An identity absent from them is included.
            inventory[key] = key not in excluded
        self.driver_inventory = inventory
        self._render_driver_inventory()

    def _render_driver_inventory(self) -> None:
        while self.drivers_options_layout.count():
            item = self.drivers_options_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._driver_option_widgets.clear()
        for (car_index, name), included in self.driver_inventory.items():
            key = (car_index, name)
            option = QCheckBox(name)
            option.setObjectName("driverOption")
            option.setAccessibleName(name)
            option.setToolTip(f"Car index {car_index}: {name}")
            option.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            # Driver selection is a setting, so a Recording run locks these
            # controls like every other setting control.
            option.setEnabled(self._activity != "record")
            option.setChecked(included)
            option.setProperty("car_idx", car_index)
            option.setProperty("driver_name", name)
            option.toggled.connect(
                lambda checked, option_key=key: self._on_driver_option_toggled(
                    option_key, checked
                )
            )
            self._driver_option_widgets[key] = option
            self.drivers_options_layout.addWidget(option)
        self.drivers_empty.setVisible(not self.driver_inventory)
        self.drivers_options.setVisible(bool(self.driver_inventory))
        self.drivers_scroll.setVisible(bool(self.driver_inventory))
        self._apply_driver_search()
        self._update_drivers_button()

    def _apply_driver_search(self) -> None:
        """Narrow the visible options without changing the full inventory."""

        needle = self.drivers_search.text().strip().casefold()
        for (_, name), option in self._driver_option_widgets.items():
            option.setVisible(not needle or needle in name.casefold())

    def _on_driver_search_changed(self, _text: str) -> None:
        self._apply_driver_search()

    def _set_all_drivers(self, included: bool) -> None:
        """Apply All / None to the full replay list, not just the search hits."""

        if self._loading_settings or self._activity == "record":
            return
        for key in self.driver_inventory:
            self.driver_inventory[key] = included
        for option in self._driver_option_widgets.values():
            option.blockSignals(True)
            option.setChecked(included)
            option.blockSignals(False)
        self._save_driver_exclusions()
        self._reapply_driver_filter()

    def _on_driver_option_toggled(
        self, key: tuple[int, str], included: bool
    ) -> None:
        if self._loading_settings or self._activity == "record":
            return
        self.driver_inventory[key] = included
        self._save_driver_exclusions()
        self._reapply_driver_filter()

    def _save_driver_exclusions(self) -> None:
        """Persist only excluded car-index/reported-name pairs."""

        if self._loading_settings or self._activity == "record":
            return
        # Keep exclusions for identities absent from the current replay: a
        # future replay with that driver must still honour the saved choice.
        excluded = {
            key for key in self._saved_driver_exclusions()
            if key not in self.driver_inventory
        }
        excluded.update(
            key for key, included in self.driver_inventory.items() if not included
        )
        settings = replace(
            self._current_settings,
            excluded_drivers=[
                {"car_idx": index, "driver_name": name}
                for index, name in sorted(excluded)
            ],
        )
        self._persist_settings(settings, announce=False)
        self._update_drivers_button()

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setSpacing(10)

        title_row = QWidget()
        title_row.setObjectName("titleRow")
        title_layout = QHBoxLayout(title_row)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel("irHighlights")
        title.setObjectName("title")
        title_layout.addWidget(title)
        title_layout.addStretch()
        self.connection_icon = QLabel("○")
        self.connection_icon.setObjectName("connectionIcon")
        self.connection_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title_layout.addWidget(self.connection_icon)
        layout.addWidget(title_row)

        subtitle = QLabel(
            "Replay markers • optional candidates • native iRacing video capture"
        )
        subtitle.setObjectName("subtitle")
        layout.addWidget(subtitle)

        settings_grid_host = QWidget()
        settings_grid_host.setObjectName("settingsGrid")
        settings_grid = QGridLayout(settings_grid_host)
        settings_grid.setSpacing(10)

        controls = QGroupBox("Controls")
        controls.setObjectName("controlsSection")
        controls_layout = QVBoxLayout(controls)
        discovery_row = QHBoxLayout()
        self.preflight_btn = QPushButton("Check iRacing")
        self.preflight_btn.clicked.connect(self._start_preflight)
        self.scan_btn = QPushButton("Find replay markers")
        self.scan_btn.clicked.connect(self._start_official_scan)
        self.hints_btn = QPushButton("Find candidates")
        self.hints_btn.clicked.connect(self._start_hint_scan)
        discovery_row.addWidget(self.preflight_btn)
        discovery_row.addWidget(self.scan_btn)
        discovery_row.addWidget(self.hints_btn)
        discovery_row.addStretch()
        controls_layout.addLayout(discovery_row)

        # Authoritative status text stays available to handlers and tests; the
        # title-row icon is the only visible connection indicator.
        self.connection_status = StatusLabel("Check iRacing before discovery or recording.")
        self.connection_status.setObjectName("connectionStatus")
        self.connection_status.setHidden(True)
        self._refresh_connection_icon()
        controls_layout.addWidget(self.connection_status)

        action_host = QWidget()
        action_host.setObjectName("actionGrid")
        action_grid = QGridLayout(action_host)
        self.jump_btn = QPushButton("Jump to selected event")
        self.jump_btn.clicked.connect(self._jump_to_selected)
        self.record_btn = QPushButton("Record selected native clips")
        self.record_btn.clicked.connect(self._start_recording)
        self.stop_btn = QPushButton("Stop safely")
        self.stop_btn.clicked.connect(self._stop_all)
        self.clear_events_btn = QPushButton("Clear event table")
        self.clear_events_btn.clicked.connect(self._on_clear_events)
        action_grid.addWidget(self.jump_btn, 0, 0)
        action_grid.addWidget(self.record_btn, 0, 1)
        action_grid.addWidget(self.stop_btn, 1, 0, 1, 2)
        action_grid.addWidget(self.clear_events_btn, 2, 0, 1, 2)
        controls_layout.addWidget(action_host)
        settings_grid.addWidget(controls, 0, 0)

        settings_box = QGroupBox("Recording settings")
        recording_grid = QGridLayout(settings_box)
        self.pre = QDoubleSpinBox()
        self.pre.setRange(0, 60)
        self.pre.setDecimals(1)
        self.pre.setSuffix(" sec before")
        self.post = QDoubleSpinBox()
        self.post.setRange(0, 90)
        self.post.setDecimals(1)
        self.post.setSuffix(" sec after")
        self.output = QLineEdit(str(default_output_dir()))
        self.output_btn = QPushButton("Output folder…")
        self.output_btn.clicked.connect(self._browse_output)
        self.video_dir = QLineEdit(str(default_video_dir()))
        self.video_btn = QPushButton("Native video folder…")
        self.video_btn.clicked.connect(self._browse_video_dir)
        self.auto_camera = QCheckBox("Use iRacing Incident auto-shot")
        self.auto_camera.setToolTip(
            "Controls only iRacing's Incident auto-shot bit. Recording and Jump always "
            "focus the Event's driver car with the Incident camera group and Cam #; "
            "this checkbox does not turn camera focus on or off."
        )
        self.camera_group_combo = QComboBox()
        self.camera_group_combo.setEditable(True)
        self.camera_group_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.camera_group_combo.setMinimumWidth(220)
        self.camera_group_combo.currentIndexChanged.connect(self._sync_incident_camera_fields)
        self.camera_group_combo.activated.connect(self._on_incident_group_activated)
        self.camera_group_combo.editTextChanged.connect(self._on_incident_group_edited)
        self.camera_index = QSpinBox()
        self.camera_index.setRange(0, 99)
        self.camera_index.setToolTip(
            "Camera number within the selected iRacing camera group (0 = first camera in that group)."
        )
        self._camera_groups: list[dict[str, object]] = []
        self._camera_group_name = ""
        self._session_options: list[dict[str, object]] = []
        self._session_checkboxes: dict[int, QCheckBox] = {}
        self._scan_sessions_mode = "current"
        self._scan_session_nums: list[int] = []
        self._current_replay_session_num: int | None = None
        self._iracing_ready = False
        self._set_camera_group_options(self.camera_group_combo, 1)

        recording_grid.addWidget(QLabel("Clip timing:"), 0, 0)
        recording_grid.addWidget(self.pre, 0, 1)
        recording_grid.addWidget(self.post, 0, 2)
        recording_grid.addWidget(self.auto_camera, 0, 3)
        recording_grid.addWidget(QLabel("Incident camera:"), 0, 4)
        recording_grid.addWidget(self.camera_group_combo, 0, 5, 1, 2)
        recording_grid.addWidget(QLabel("Cam #:"), 0, 7)
        recording_grid.addWidget(self.camera_index, 0, 8)
        recording_grid.addWidget(QLabel("Output:"), 1, 0)
        recording_grid.addWidget(self.output, 1, 1, 1, 7)
        recording_grid.addWidget(self.output_btn, 1, 8)
        recording_grid.addWidget(QLabel("iRacing video folder:"), 2, 0)
        recording_grid.addWidget(self.video_dir, 2, 1, 1, 7)
        recording_grid.addWidget(self.video_btn, 2, 8)
        settings_grid.addWidget(settings_box, 0, 1)

        race_box = QGroupBox()
        race_grid = QGridLayout(race_box)
        self.race_start_enabled = QCheckBox("Enable race start synthetic event")
        self.race_start_auto_detect = QCheckBox("Auto-detect race start")
        self.race_start_camera_combo = QComboBox()
        self.race_start_camera_combo.setEditable(True)
        self.race_start_camera_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.race_start_camera_combo.setMinimumWidth(220)
        self.race_start_camera_combo.currentIndexChanged.connect(self._sync_race_start_camera_fields)
        self.race_start_camera_index = QSpinBox()
        self.race_start_camera_index.setRange(0, 99)
        self.race_start_camera_index.setToolTip(
            "Camera number within the selected far camera group (0 = first camera in that group)."
        )
        self._set_camera_group_options(self.race_start_camera_combo, 1)
        self.mark_race_start_btn = QPushButton("Mark race start")
        self.mark_race_start_btn.clicked.connect(self._mark_race_start)
        self.mark_race_corner_btn = QPushButton("Mark first corner")
        self.mark_race_corner_btn.clicked.connect(self._mark_race_corner)
        self.clear_race_marks_btn = QPushButton("Clear marks")
        self.clear_race_marks_btn.clicked.connect(self._clear_race_marks)
        self.race_start_scan_btn = QPushButton("Add race start event")
        self.race_start_scan_btn.clicked.connect(self._start_race_start_scan)
        self.refresh_cameras_btn = QPushButton("Refresh cameras")
        self.refresh_cameras_btn.clicked.connect(self._refresh_camera_groups)
        self.race_start_status = QLabel("No race start marks")
        self.race_start_status.setWordWrap(True)
        race_grid.addWidget(self.race_start_enabled, 0, 0, 1, 2)
        race_grid.addWidget(self.race_start_auto_detect, 0, 2, 1, 2)
        race_grid.addWidget(QLabel("Far camera:"), 1, 0)
        race_grid.addWidget(self.race_start_camera_combo, 1, 1, 1, 2)
        race_grid.addWidget(QLabel("Cam #:"), 1, 3)
        race_grid.addWidget(self.race_start_camera_index, 1, 4)
        race_grid.addWidget(self.mark_race_start_btn, 2, 0)
        race_grid.addWidget(self.mark_race_corner_btn, 2, 1)
        race_grid.addWidget(self.clear_race_marks_btn, 2, 2)
        race_grid.addWidget(self.race_start_scan_btn, 2, 3)
        race_grid.addWidget(self.refresh_cameras_btn, 2, 4)
        race_grid.addWidget(self.race_start_status, 3, 0, 1, 5)
        self.race_start_section = CollapsibleSection("Race start clip", expanded=True)
        self.race_start_section.setContentLayout(race_grid)
        settings_grid.addWidget(self.race_start_section, 1, 1)

        self.overlay_enabled = QCheckBox("Create the Final video with Overlays")
        self.overlay_enabled.setToolTip(
            "Overlays create the Final video. Uncheck for Native-only mode (diagnostic): "
            "Native clips and a Combined video, with no Final video."
        )
        self.native_only_note = QLabel(
            "Native-only mode (diagnostic): produces Native clips and a Combined video "
            "with no Final video."
        )
        self.native_only_note.setObjectName("nativeOnlyNote")
        self.native_only_note.setWordWrap(True)
        self.native_only_note.setToolTip(
            "Native-only mode (diagnostic): with Overlays unchecked, a run produces "
            "Native clips and a Combined video, with no Final video. "
            "The real-time B-roll pass is skipped."
        )
        self.event_name = QLineEdit()
        self.event_name.setPlaceholderText("Defaults to the detected track name")
        self.detected_track = QLabel("Detected: —")
        self.detected_track.setObjectName("detectedTrack")
        self.intro_seconds = QDoubleSpinBox()
        self.intro_seconds.setRange(0, 30)
        self.intro_seconds.setDecimals(1)
        self.intro_seconds.setSuffix(" sec")
        self.broll_enabled = QCheckBox("Record B-roll intro (uses real replay time)")
        self.broll_camera_group = QSpinBox()
        self.broll_camera_group.setRange(1, 99)
        self.broll_camera_index = QSpinBox()
        self.broll_camera_index.setRange(0, 99)
        self.broll_start_frame = QSpinBox()
        self.broll_start_frame.setRange(0, 10_000_000)
        self.broll_seconds = QDoubleSpinBox()
        self.broll_seconds.setRange(1, 30)
        self.broll_seconds.setDecimals(1)
        self.broll_seconds.setSuffix(" sec")
        self.broll_time_offset = QDoubleSpinBox()
        self.broll_time_offset.setRange(-30, 30)
        self.broll_time_offset.setDecimals(2)
        self.broll_time_offset.setSuffix(" sec")
        self.leaderboard_enabled = QCheckBox("Burn in standings (inside selected clips)")
        self.leaderboard_rows = QSpinBox()
        self.leaderboard_rows.setRange(3, 12)
        self.overlay_font_family = QLineEdit("Arial")
        self.overlay_fonts_dir = QLineEdit()
        self.overlay_fonts_dir.setPlaceholderText("Empty uses the Windows Fonts folder")
        self.font_dir_btn = QPushButton("Fonts folder…")
        self.font_dir_btn.clicked.connect(self._browse_fonts_dir)
        self.overlay_time_offset = QDoubleSpinBox()
        self.overlay_time_offset.setRange(-30, 30)
        self.overlay_time_offset.setDecimals(2)
        self.overlay_time_offset.setSuffix(" sec")
        self.overlay_width = QSpinBox()
        self.overlay_width.setRange(0, 7680)
        self.overlay_height = QSpinBox()
        self.overlay_height.setRange(0, 4320)
        self.overlay_fps = QSpinBox()
        self.overlay_fps.setRange(0, 240)

        self.broll_enabled.setToolTip(
            "Records a separate replay pass in real time before the selected Events; "
            "the pass adds the configured B-roll length (plus file flush time) to the run. "
            "Skipped in Native-only mode (no Final video); "
            "the saved setting is kept for overlay runs."
        )
        self.broll_camera_group.setToolTip("Camera group used for the B-roll pass (leader camera).")
        self.broll_camera_index.setToolTip(
            "Camera number within the B-roll camera group (0 = first camera in that group)."
        )
        self.broll_time_offset.setToolTip(
            "Shifts the intro event/title cues inside the rendered intro (clamped to its length)."
        )
        self.overlay_time_offset.setToolTip(
            "Correction for native clips that start with a pause; shifts all overlay cue times."
        )
        for spinbox, accessible_name in (
            (self.overlay_width, "Fallback width"),
            (self.overlay_height, "Fallback height"),
            (self.overlay_fps, "Fallback FPS"),
        ):
            spinbox.setToolTip("Fallback only when FFmpeg cannot read the native clip geometry.")
            spinbox.setAccessibleName(accessible_name)

        # Primary controls stay visible in a compact two-column grid.
        primary_host = QWidget()
        primary_host.setObjectName("overlayPrimaryGrid")
        primary_grid = QGridLayout(primary_host)
        primary_grid.setContentsMargins(0, 0, 0, 0)
        primary_grid.addWidget(self.overlay_enabled, 0, 0, 1, 2)
        primary_grid.addWidget(QLabel("Video title"), 1, 0)
        primary_grid.addWidget(self.event_name, 1, 1)
        primary_grid.addWidget(self.detected_track, 2, 0, 1, 2)
        primary_grid.addWidget(QLabel("Intro length:"), 3, 0)
        primary_grid.addWidget(self.intro_seconds, 3, 1)
        primary_grid.addWidget(QLabel("Leaderboard rows:"), 4, 0)
        primary_grid.addWidget(self.leaderboard_rows, 4, 1)
        primary_grid.addWidget(self.leaderboard_enabled, 5, 0, 1, 2)

        self.overlay_advanced_toggle = QToolButton()
        self.overlay_advanced_toggle.setObjectName("overlayAdvancedToggle")
        self.overlay_advanced_toggle.setCheckable(True)
        self.overlay_advanced_toggle.setText("Show ▸")
        self.overlay_advanced_toggle.toggled.connect(self._on_overlay_advanced_toggled)

        self.overlay_advanced_panel = QWidget()
        self.overlay_advanced_panel.setObjectName("overlayAdvancedPanel")
        advanced_grid = QGridLayout(self.overlay_advanced_panel)
        advanced_grid.setContentsMargins(0, 0, 0, 0)
        advanced_grid.addWidget(self.broll_enabled, 0, 0, 1, 4)
        advanced_grid.addWidget(QLabel("B-roll camera group:"), 1, 0)
        advanced_grid.addWidget(self.broll_camera_group, 1, 1)
        advanced_grid.addWidget(QLabel("Cam #:"), 1, 2)
        advanced_grid.addWidget(self.broll_camera_index, 1, 3)
        advanced_grid.addWidget(QLabel("B-roll start frame:"), 2, 0)
        advanced_grid.addWidget(self.broll_start_frame, 2, 1)
        advanced_grid.addWidget(QLabel("B-roll length:"), 2, 2)
        advanced_grid.addWidget(self.broll_seconds, 2, 3)
        advanced_grid.addWidget(QLabel("B-roll time offset:"), 3, 0)
        advanced_grid.addWidget(self.broll_time_offset, 3, 1)
        advanced_grid.addWidget(QLabel("Font family:"), 4, 0)
        advanced_grid.addWidget(self.overlay_font_family, 4, 1)
        advanced_grid.addWidget(QLabel("Fonts folder:"), 5, 0)
        advanced_grid.addWidget(self.overlay_fonts_dir, 5, 1)
        advanced_grid.addWidget(self.font_dir_btn, 5, 2)
        advanced_grid.addWidget(QLabel("Cue time offset:"), 6, 0)
        advanced_grid.addWidget(self.overlay_time_offset, 6, 1)
        advanced_grid.addWidget(QLabel("Fallback size:"), 7, 0)
        advanced_grid.addWidget(self.overlay_width, 7, 1)
        advanced_grid.addWidget(self.overlay_height, 7, 2)
        advanced_grid.addWidget(self.overlay_fps, 7, 3)
        self.overlay_advanced_panel.setVisible(False)

        overlay_content = QVBoxLayout()
        overlay_content.addWidget(primary_host)
        overlay_content.addWidget(_advanced_strip(
            "Advanced Options — B-roll, fonts, cue time offset, fallback size/FPS",
            self.overlay_advanced_toggle,
        ))
        overlay_content.addWidget(self.overlay_advanced_panel)

        self.overlay_section = CollapsibleSection(
            "Overlay (titles, intro and leaderboard)", expanded=True
        )
        self.overlay_section.setContentLayout(overlay_content)
        settings_grid.addWidget(self.overlay_section, 2, 1)
        layout.addWidget(settings_grid_host)
        # Kept outside the collapsed Overlay section so the diagnostic promise
        # is always visible, even when Overlays are not expanded.
        layout.addWidget(self.native_only_note)

        sessions_box = QGroupBox("Sessions to scan")
        sessions_layout = QVBoxLayout(sessions_box)
        sessions_top = QHBoxLayout()
        self.sessions_current_btn = QPushButton("Current session")
        self.sessions_current_btn.clicked.connect(self._select_current_session)
        self.sessions_all_btn = QPushButton("All")
        self.sessions_all_btn.clicked.connect(self._select_all_sessions)
        quick_btn_width = max(
            self.sessions_current_btn.sizeHint().width(),
            self.sessions_all_btn.sizeHint().width(),
        )
        self.sessions_current_btn.setFixedWidth(quick_btn_width)
        self.sessions_all_btn.setFixedWidth(quick_btn_width)
        sessions_top.addWidget(self.sessions_current_btn)
        sessions_top.addWidget(self.sessions_all_btn)
        sessions_top.addStretch()
        self.sessions_hint = QLabel("Defaults to the current Replay Session")
        self.sessions_hint.setObjectName("detectedTrack")
        sessions_top.addWidget(self.sessions_hint)
        sessions_layout.addLayout(sessions_top)

        self.sessions_container = QWidget()
        self.sessions_row = QHBoxLayout(self.sessions_container)
        self.sessions_row.setContentsMargins(0, 0, 0, 0)
        self.sessions_row.setSpacing(12)
        self.sessions_placeholder = QLabel(
            "Load an iRacing replay and click Check iRacing to list sessions."
        )
        self.sessions_placeholder.setWordWrap(True)
        self.sessions_row.addWidget(self.sessions_placeholder)
        self.sessions_row.addStretch()
        sessions_layout.addWidget(self.sessions_container)

        sessions_note = QLabel(
            "Applies to “Find replay markers” and “Find candidates”."
        )
        sessions_note.setWordWrap(True)
        sessions_note.setObjectName("detectedTrack")
        sessions_layout.addWidget(sessions_note)
        settings_grid.addWidget(sessions_box, 1, 0)

        # The review toolbar keeps the live count and drawer controls visible
        # while the option panels open only on demand. Its grid wraps to a
        # second row so no control is pushed beyond the window at desktop
        # widths.
        toolbar = QWidget()
        toolbar.setObjectName("reviewToolbar")
        toolbar_layout = QGridLayout(toolbar)
        toolbar_layout.setContentsMargins(0, 0, 0, 0)
        toolbar_layout.setHorizontalSpacing(12)
        toolbar_layout.setVerticalSpacing(4)
        self.filter_count = QLabel("0 of 0 Events included")
        self.filter_count.setObjectName("filterCount")
        self.filter_count.setStyleSheet("font-weight: bold;")
        self.filter_count.setWordWrap(True)
        toolbar_layout.addWidget(self.filter_count, 0, 0, 1, 2)

        # Autoscroll is a review-table control, not an Event type filter: it
        # stays visible while both drawers are collapsed.
        self.chk_autoscroll = QCheckBox("Autoscroll to latest Event")
        self.chk_autoscroll.setObjectName("autoscrollToggle")
        self.chk_autoscroll.setToolTip(
            "Follow the most recently added or Status-updated Event in the review table."
        )
        self.chk_autoscroll.setChecked(True)
        toolbar_layout.addWidget(self.chk_autoscroll, 0, 2)

        self.hide_excluded_toggle = QCheckBox("Hide excluded")
        self.hide_excluded_toggle.setObjectName("hideExcludedToggle")
        self.hide_excluded_toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.hide_excluded_toggle.setToolTip(
            "Hide excluded Events without changing Include. "
            "Turn it off to list them again."
        )
        self.hide_excluded_toggle.toggled.connect(self._on_hide_excluded_toggled)
        toolbar_layout.addWidget(
            self.hide_excluded_toggle, 0, 3, 1, 1, Qt.AlignmentFlag.AlignRight
        )

        self.event_types_toggle = QToolButton()
        self.event_types_toggle.setObjectName("eventTypesToggle")
        self.event_types_toggle.setText("Event types")
        self.event_types_toggle.setAccessibleName("Event types drawer")
        self.event_types_toggle.setCheckable(True)
        self.event_types_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.event_types_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.event_types_toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.event_types_toggle.toggled.connect(self._on_event_types_toggled)
        toolbar_layout.addWidget(self.event_types_toggle, 1, 0)

        self.drivers_toggle = QToolButton()
        self.drivers_toggle.setObjectName("driversToggle")
        self.drivers_toggle.setText("Drivers (0 of 0 included)")
        self.drivers_toggle.setAccessibleName("Drivers to include drawer")
        self.drivers_toggle.setCheckable(True)
        self.drivers_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.drivers_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.drivers_toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.drivers_toggle.toggled.connect(self._on_drivers_toggled)
        toolbar_layout.addWidget(self.drivers_toggle, 1, 1, 1, 3)
        toolbar_layout.setColumnStretch(3, 1)
        layout.addWidget(toolbar)

        self.event_types_panel = QWidget()
        self.event_types_panel.setObjectName("eventTypesPanel")
        event_types_layout = QVBoxLayout(self.event_types_panel)
        event_types_layout.setContentsMargins(0, 0, 0, 0)

        filters_box = QGroupBox("Review filters — included Event types")
        filters_box.setObjectName("reviewFilters")
        filters_layout = QVBoxLayout(filters_box)
        checkbox_grid = QGridLayout()
        checkbox_grid.setHorizontalSpacing(12)
        self.filter_checkboxes = {}
        for index, (key, label) in enumerate(event_type_options()):
            checkbox = QCheckBox(label)
            checkbox.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.filter_checkboxes[key] = checkbox
            row, column = divmod(index, 3)
            checkbox_grid.addWidget(checkbox, row, column)
        checkbox_grid.setColumnStretch(3, 1)
        # Stable attribute names keep the existing filter behaviour readable;
        # the mapping itself is the authoritative set of options.
        self.chk_race_start = self.filter_checkboxes.get("race_start")
        self.chk_marker = self.filter_checkboxes.get("replay_marker")
        self.chk_player_incident = self.filter_checkboxes.get("player_incident")
        self.chk_spin = self.filter_checkboxes.get("spin")
        self.chk_offtrack = self.filter_checkboxes.get("offtrack")
        self.chk_nearmiss = self.filter_checkboxes.get("near_miss")
        filters_layout.addLayout(checkbox_grid)

        filter_note = QLabel(
            "Applies to Events already in the review table · changes Include, "
            "not candidate discovery."
        )
        filter_note.setWordWrap(True)
        filters_layout.addWidget(filter_note)
        event_types_layout.addWidget(filters_box)
        self.event_types_panel.setVisible(False)
        layout.addWidget(self.event_types_panel)

        self.drivers_panel = QWidget()
        self.drivers_panel.setObjectName("driversPanel")
        panel_layout = QVBoxLayout(self.drivers_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)

        drivers_box = QGroupBox("Drivers to include")
        drivers_box.setObjectName("driverInventory")
        drivers_layout = QVBoxLayout(drivers_box)
        self.drivers_empty = QLabel("No replay drivers available")
        self.drivers_empty.setObjectName("driversEmpty")
        self.drivers_empty.setWordWrap(True)
        drivers_layout.addWidget(self.drivers_empty)

        driver_controls = QWidget()
        driver_controls_row = QHBoxLayout(driver_controls)
        driver_controls_row.setContentsMargins(0, 0, 0, 0)
        driver_controls_row.setSpacing(8)
        self.drivers_search = QLineEdit()
        self.drivers_search.setObjectName("driversSearch")
        self.drivers_search.setAccessibleName("Search drivers")
        self.drivers_search.setPlaceholderText("Search drivers")
        self.drivers_search.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        driver_controls_row.addWidget(self.drivers_search)
        self.drivers_select_all = QPushButton("All")
        self.drivers_select_all.setObjectName("driversSelectAll")
        self.drivers_select_all.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        driver_controls_row.addWidget(self.drivers_select_all)
        self.drivers_select_none = QPushButton("None")
        self.drivers_select_none.setObjectName("driversSelectNone")
        self.drivers_select_none.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        driver_controls_row.addWidget(self.drivers_select_none)
        self.drivers_search.textChanged.connect(self._on_driver_search_changed)
        self.drivers_select_all.clicked.connect(lambda: self._set_all_drivers(True))
        self.drivers_select_none.clicked.connect(lambda: self._set_all_drivers(False))
        drivers_layout.addWidget(driver_controls)

        self.drivers_count = QLabel("0 of 0 included")
        self.drivers_count.setObjectName("driversCount")
        drivers_layout.addWidget(self.drivers_count)

        self.drivers_scroll = QScrollArea()
        self.drivers_scroll.setObjectName("driversScrollArea")
        self.drivers_scroll.setWidgetResizable(True)
        self.drivers_scroll.setMaximumHeight(240)
        self.drivers_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.drivers_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.drivers_options = QWidget()
        self.drivers_options.setObjectName("driverOptions")
        self.drivers_options_layout = QVBoxLayout(self.drivers_options)
        self.drivers_options_layout.setContentsMargins(0, 0, 0, 0)
        self.drivers_scroll.setWidget(self.drivers_options)
        drivers_layout.addWidget(self.drivers_scroll)
        panel_layout.addWidget(drivers_box)
        self.drivers_panel.setVisible(False)
        layout.addWidget(self.drivers_panel)

        thresholds_box = QGroupBox("Candidate thresholds")
        thresholds_layout = QVBoxLayout(thresholds_box)
        summary = QLabel(
            "Detection limits are hidden until Advanced Options is opened."
        )
        summary.setWordWrap(True)
        thresholds_layout.addWidget(summary)

        self.candidate_advanced_toggle = QToolButton()
        self.candidate_advanced_toggle.setObjectName("candidateAdvancedToggle")
        self.candidate_advanced_toggle.setCheckable(True)
        self.candidate_advanced_toggle.setText("Show ▸")
        self.candidate_advanced_toggle.toggled.connect(self._on_candidate_advanced_toggled)
        thresholds_layout.addWidget(
            _advanced_strip("Advanced Options", self.candidate_advanced_toggle)
        )

        self.candidate_advanced_panel = QWidget()
        self.candidate_advanced_panel.setObjectName("candidateAdvancedPanel")
        thresholds_grid = QGridLayout(self.candidate_advanced_panel)
        thresholds_grid.setContentsMargins(0, 0, 0, 0)
        self.threshold_player_incident = QSpinBox()
        self.threshold_player_incident.setRange(1, 50)
        self.threshold_player_incident.setSuffix(" incidents")
        self.threshold_player_incident.setToolTip(
            "Minimum increase in the player's incident counter for a Player incident count Candidate."
        )
        self.threshold_offtrack = QSpinBox()
        self.threshold_offtrack.setRange(1, 20)
        self.threshold_offtrack.setSuffix(" samples")
        self.threshold_offtrack.setToolTip(
            "Consecutive off-track samples before an Off-track Candidate."
        )
        self.threshold_spin = QDoubleSpinBox()
        self.threshold_spin.setRange(0.1, 10.0)
        self.threshold_spin.setDecimals(2)
        self.threshold_spin.setSingleStep(0.05)
        self.threshold_spin.setSuffix(" rad/s")
        self.threshold_spin.setToolTip("Minimum yaw rate for a Spin Candidate.")
        self.threshold_nearmiss = QDoubleSpinBox()
        self.threshold_nearmiss.setRange(0.000001, 0.01)
        self.threshold_nearmiss.setDecimals(6)
        self.threshold_nearmiss.setSingleStep(0.000001)
        self.threshold_nearmiss.setSuffix(" lap")
        self.threshold_nearmiss.setToolTip(
            "Maximum longitudinal lap-fraction gap for a Near-miss candidate."
        )
        thresholds_grid.addWidget(QLabel("Player incident count increase:"), 0, 0)
        thresholds_grid.addWidget(self.threshold_player_incident, 0, 1)
        thresholds_grid.addWidget(QLabel("Off-track samples:"), 0, 2)
        thresholds_grid.addWidget(self.threshold_offtrack, 0, 3)
        thresholds_grid.addWidget(QLabel("Spin yaw rate:"), 1, 0)
        thresholds_grid.addWidget(self.threshold_spin, 1, 1)
        thresholds_grid.addWidget(QLabel("Near-miss lap gap:"), 2, 0)
        thresholds_grid.addWidget(self.threshold_nearmiss, 2, 1)
        self.candidate_advanced_panel.setVisible(False)
        thresholds_layout.addWidget(self.candidate_advanced_panel)
        settings_grid.addWidget(thresholds_box, 2, 0)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["Include", "Frame", "Replay time", "Drivers", "Type",
             "Provenance", "Severity", "Evidence", "Status"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(220)
        self.table.verticalHeader().setDefaultSectionSize(30)
        # Only the Drivers cell (column 3) carries ItemIsEditable; every other
        # cell clears that flag so double-clicking elsewhere cannot edit it.
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.itemChanged.connect(self._on_driver_names_changed)
        self.table.itemSelectionChanged.connect(self._update_controls)
        header = self.table.horizontalHeader()
        for column in (0, 1, 2, 3, 4, 5, 6, 8):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 2)

        # Progress and status log share one full-width strip below the review
        # block. Both keep their original attributes and authoritative content;
        # only their presentation is grouped and named for the window width.
        status_strip = QWidget()
        status_strip.setObjectName("statusStrip")
        status_layout = QVBoxLayout(status_strip)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(2)

        progress_label = QLabel("Progress")
        progress_label.setObjectName("progressLabel")
        status_layout.addWidget(progress_label)

        self.progress = QProgressBar()
        self.progress.setObjectName("progressBar")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        status_layout.addWidget(self.progress)

        log_label = QLabel("Status log")
        log_label.setObjectName("statusLogLabel")
        status_layout.addWidget(log_label)

        self.log = QTextEdit()
        self.log.setObjectName("statusLog")
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(90)
        self.log.setMaximumHeight(150)
        status_layout.addWidget(self.log)
        layout.addWidget(status_strip)

        self.setStyleSheet(
            """
            QMainWindow,QWidget { background:#171b22; color:#e7eaf0; }
            QLabel#title { font-size:24px; font-weight:700; }
            QLabel#subtitle { color:#9aa4b2; }
            QLabel#connectionStatus { color:#9cc9ff; font-weight:600; }
            QLabel#detectedTrack { color:#9aa4b2; }
            QLabel#progressLabel, QLabel#statusLogLabel { color:#9aa4b2; font-weight:600; }
            QGroupBox { border:1px solid #394352; border-radius:8px; margin-top:8px;
                        padding:10px; font-weight:600; }
            QToolButton { border:1px solid #394352; border-radius:6px; padding:6px 10px;
                          font-weight:600; background:#202733; }
            QToolButton:checked { background:#243041; }
            QLineEdit,QDoubleSpinBox,QSpinBox,QTableWidget,QTextEdit {
                background:#202733; border:1px solid #3b4656; border-radius:5px; padding:6px;
            }
            QPushButton { background:#315f9d; border:0; border-radius:6px; padding:8px 12px;
                          font-weight:600; }
            QPushButton:disabled { background:#424b58; color:#aab2bd; }
            QHeaderView::section { background:#2a3442; padding:7px; border:0; }
            QTableWidget { gridline-color:#394352; }
            QTableWidget::item { padding:5px; }
            """
        )

        # Every widget that edits a setting is saved as soon as it changes.
        # The workflow buttons have their own busy handling and are kept out.
        self._settings_controls: list[QWidget] = [
            self.pre,
            self.post,
            self.output,
            self.output_btn,
            self.video_dir,
            self.video_btn,
            self.auto_camera,
            self.camera_group_combo,
            self.camera_index,
            self.race_start_enabled,
            self.race_start_auto_detect,
            self.race_start_camera_combo,
            self.race_start_camera_index,
            self.overlay_enabled,
            self.event_name,
            self.intro_seconds,
            self.broll_enabled,
            self.broll_camera_group,
            self.broll_camera_index,
            self.broll_start_frame,
            self.broll_seconds,
            self.broll_time_offset,
            self.leaderboard_enabled,
            self.leaderboard_rows,
            self.overlay_font_family,
            self.overlay_fonts_dir,
            self.font_dir_btn,
            self.overlay_time_offset,
            self.overlay_width,
            self.overlay_height,
            self.overlay_fps,
            *self.filter_checkboxes.values(),
            self.chk_autoscroll,
            self.drivers_search,
            self.drivers_select_all,
            self.drivers_select_none,
            self.threshold_player_incident,
            self.threshold_offtrack,
            self.threshold_spin,
            self.threshold_nearmiss,
        ]
        for spinbox in (
            self.pre,
            self.post,
            self.camera_index,
            self.race_start_camera_index,
            self.intro_seconds,
            self.broll_camera_group,
            self.broll_camera_index,
            self.broll_start_frame,
            self.broll_seconds,
            self.broll_time_offset,
            self.leaderboard_rows,
            self.overlay_time_offset,
            self.overlay_width,
            self.overlay_height,
            self.overlay_fps,
            self.threshold_player_incident,
            self.threshold_offtrack,
            self.threshold_spin,
            self.threshold_nearmiss,
        ):
            spinbox.valueChanged.connect(self._queue_save_settings)
        for line_edit in (
            self.output,
            self.video_dir,
            self.event_name,
            self.overlay_font_family,
            self.overlay_fonts_dir,
        ):
            line_edit.textChanged.connect(self._queue_save_settings)
        for checkbox in (
            self.auto_camera,
            self.race_start_enabled,
            self.race_start_auto_detect,
            self.broll_enabled,
            self.leaderboard_enabled,
            *self.filter_checkboxes.values(),
            self.chk_autoscroll,
        ):
            checkbox.toggled.connect(self._queue_save_settings)
        # B-roll depends on Overlays; refresh its enabled state as well as saving.
        self.overlay_enabled.toggled.connect(self._on_overlay_enabled_toggled)
        for combo in (self.camera_group_combo, self.race_start_camera_combo):
            combo.currentIndexChanged.connect(self._queue_save_settings)
            combo.activated.connect(self._queue_save_settings)
            combo.editTextChanged.connect(self._queue_save_settings)
        # A Review filter changes Include on Events already in the table as
        # well as the creation-time default for later matching Events.
        for key, checkbox in self.filter_checkboxes.items():
            checkbox.toggled.connect(
                lambda _checked, filter_key=key: self._apply_review_filter(filter_key)
            )

    # Glyph, colour and accessible label for each authoritative state. Status
    # text is deliberately absent: it may only refine the tooltip.
    _CONNECTION_ICON = {
        "not_connected": ("○", "#9aa4b2", "not connected"),
        "checking": ("◌", "#e9bd62", "checking"),
        "connected": ("●", "#7fd6a0", "connected"),
        "unavailable": ("✕", "#e06c75", "unavailable"),
    }

    def _set_connection_state(self, state: str) -> None:
        """Set the authoritative connection state and refresh the title icon."""

        self._connection_state = state
        self._refresh_connection_icon()

    def _refresh_connection_icon(self) -> None:
        """Render the explicit connection state in the title-row icon."""

        glyph, color, label = self._CONNECTION_ICON.get(
            self._connection_state, self._CONNECTION_ICON["not_connected"]
        )
        status = str(self.connection_status.text() or "").strip()
        if status == "Check iRacing before discovery or recording.":
            detail = "check iRacing before discovery or recording."
        else:
            detail = status
        tooltip = (
            f"{label.capitalize()} — {detail}"
            if detail else f"{label.capitalize()} — connection status unavailable."
        )
        self.connection_icon.setText(glyph)
        self.connection_icon.setToolTip(tooltip)
        self.connection_icon.setAccessibleName(f"iRacing connection status: {label}")
        self.connection_icon.setStyleSheet(
            f"QLabel#connectionIcon {{ color: {color}; }}"
        )

    @staticmethod
    def _set_advanced_strip(
        toggle: QToolButton, panel: QWidget, expanded: bool
    ) -> None:
        """Apply one Advanced strip's expanded state to toggle and panel."""

        toggle.setText("Hide ▾" if expanded else "Show ▸")
        panel.setVisible(expanded)

    def _on_candidate_advanced_toggled(self, expanded: bool) -> None:
        self._set_advanced_strip(
            self.candidate_advanced_toggle, self.candidate_advanced_panel, expanded
        )
        self._save_advanced_view_state()

    def _on_overlay_advanced_toggled(self, expanded: bool) -> None:
        self._set_advanced_strip(
            self.overlay_advanced_toggle, self.overlay_advanced_panel, expanded
        )
        self._save_advanced_view_state()

    @staticmethod
    def _set_drawer(toggle: QToolButton, panel: QWidget, expanded: bool) -> None:
        """Open or collapse one review drawer without changing its label."""

        toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        panel.setVisible(expanded)

    def _on_event_types_toggled(self, expanded: bool) -> None:
        self._set_drawer(self.event_types_toggle, self.event_types_panel, expanded)
        self._save_drawer_view_state()

    def _on_drivers_toggled(self, expanded: bool) -> None:
        self._set_drawer(self.drivers_toggle, self.drivers_panel, expanded)
        self._update_drivers_button()
        self._save_drawer_view_state()

    def _on_hide_excluded_toggled(self, _checked: bool) -> None:
        """Change row visibility only; Include and every Event field stay put."""

        for event in self.incidents:
            self._apply_row_visibility(event)
        self._save_drawer_view_state()

    def _apply_row_visibility(self, event: Incident) -> None:
        """Hide one excluded Event's row only while Hide excluded is on.

        Hiding uses row visibility: the Event stays in ``incidents``, keeps its
        row and its dimmed cells, and keeps its own Include choice.
        """

        row = self._row_by_event_id.get(event.event_id)
        if row is None:
            return
        hidden = self.hide_excluded_toggle.isChecked() and not event.include
        self.table.setRowHidden(row, hidden)

    def _update_drivers_button(self) -> None:
        """Show how many replay drivers are currently included."""

        included = sum(
            1 for is_included in self.driver_inventory.values() if is_included
        )
        text = f"{included} of {len(self.driver_inventory)} included"
        self.drivers_toggle.setText(f"Drivers ({text})")
        self.drivers_count.setText(text)

    def _apply_settings(self, settings: AppSettings) -> None:
        self._loading_settings = True
        try:
            self._current_settings = settings
            self.candidate_advanced_toggle.setChecked(settings.candidate_advanced_expanded)
            self.overlay_advanced_toggle.setChecked(settings.overlay_advanced_expanded)
            self.event_types_toggle.setChecked(settings.event_types_expanded)
            self.drivers_toggle.setChecked(settings.drivers_expanded)
            self.hide_excluded_toggle.setChecked(settings.hide_excluded)
            self.pre.setValue(settings.pre_roll)
            self.post.setValue(settings.post_roll)
            self.output.setText(settings.output_dir)
            self.video_dir.setText(settings.video_dir)
            self.auto_camera.setChecked(settings.auto_camera)
            self._camera_group_name = settings.camera_group_name
            self._set_camera_group_options(
                self.camera_group_combo,
                resolve_camera_group_number(
                    self._camera_groups, self._camera_group_name, settings.camera_group
                ),
            )
            self.camera_index.setValue(settings.camera_index)
            self.race_start_enabled.setChecked(settings.race_start_enabled)
            self.race_start_auto_detect.setChecked(settings.race_start_auto_detect)
            self._set_camera_group_options(
                self.race_start_camera_combo, settings.race_start_camera_group
            )
            self.race_start_camera_index.setValue(settings.race_start_camera_index)
            self.overlay_enabled.setChecked(settings.overlay_enabled)
            self.event_name.setText(settings.event_name)
            self.intro_seconds.setValue(settings.intro_seconds)
            self.broll_enabled.setChecked(settings.broll_enabled)
            self.broll_camera_group.setValue(settings.broll_camera_group)
            self.broll_camera_index.setValue(settings.broll_camera_index)
            self.broll_start_frame.setValue(settings.broll_start_frame)
            self.broll_seconds.setValue(settings.broll_seconds)
            self.broll_time_offset.setValue(settings.broll_time_offset)
            self.leaderboard_enabled.setChecked(settings.leaderboard_enabled)
            self.leaderboard_rows.setValue(settings.leaderboard_rows)
            self.overlay_font_family.setText(settings.overlay_font_family)
            self.overlay_fonts_dir.setText(settings.overlay_fonts_dir)
            self.overlay_time_offset.setValue(settings.overlay_time_offset)
            self.overlay_width.setValue(settings.overlay_width)
            self.overlay_height.setValue(settings.overlay_height)
            self.overlay_fps.setValue(settings.overlay_fps)
            filters = settings.filters
            defaults = default_event_type_filters()
            for key, _label in event_type_options():
                checkbox = self.filter_checkboxes.get(key)
                if checkbox is not None:
                    checkbox.setChecked(filters.get(key, defaults[key]))
            self.chk_autoscroll.setChecked(settings.autoscroll_enabled)
            self._update_drivers_button()
            thresholds = settings.candidate_thresholds
            threshold_widgets = {
                "player_incident": self.threshold_player_incident,
                "offtrack": self.threshold_offtrack,
                "spin": self.threshold_spin,
                "near_miss": self.threshold_nearmiss,
            }
            for key, widget in threshold_widgets.items():
                if key in DEFAULT_CANDIDATE_THRESHOLDS:
                    widget.setValue(
                        thresholds.get(key, DEFAULT_CANDIDATE_THRESHOLDS[key])
                    )  # type: ignore[arg-type]
            self._scan_sessions_mode = settings.scan_sessions_mode
            self._scan_session_nums = list(settings.scan_session_nums)
            self._rebuild_session_checkboxes()
        finally:
            self._loading_settings = False

    def _settings_from_ui(self) -> AppSettings:
        # Build on the loaded snapshot so fields with no UI control survive a
        # save (Camera plan details, for example).
        return replace(self._current_settings,
            pre_roll=self.pre.value(),
            post_roll=self.post.value(),
            output_dir=self.output.text().strip() or str(default_output_dir()),
            video_dir=self.video_dir.text().strip() or str(default_video_dir()),
            auto_camera=self.auto_camera.isChecked(),
            camera_group=self._camera_group_value(self.camera_group_combo),
            camera_group_name=self._camera_group_name,
            camera_index=self.camera_index.value(),
            race_start_enabled=self.race_start_enabled.isChecked(),
            race_start_auto_detect=self.race_start_auto_detect.isChecked(),
            race_start_camera_group=self._camera_group_value(self.race_start_camera_combo),
            race_start_camera_index=self.race_start_camera_index.value(),
            event_name=self.event_name.text().strip(),
            overlay_enabled=self.overlay_enabled.isChecked(),
            intro_seconds=self.intro_seconds.value(),
            broll_enabled=self.broll_enabled.isChecked(),
            broll_camera_group=self.broll_camera_group.value(),
            broll_camera_index=self.broll_camera_index.value(),
            broll_start_frame=self.broll_start_frame.value(),
            broll_seconds=self.broll_seconds.value(),
            broll_time_offset=self.broll_time_offset.value(),
            leaderboard_enabled=self.leaderboard_enabled.isChecked(),
            leaderboard_rows=self.leaderboard_rows.value(),
            overlay_font_family=self.overlay_font_family.text().strip() or "Arial",
            overlay_fonts_dir=self.overlay_fonts_dir.text().strip(),
            overlay_time_offset=self.overlay_time_offset.value(),
            overlay_width=self.overlay_width.value(),
            overlay_height=self.overlay_height.value(),
            overlay_fps=self.overlay_fps.value(),
            filters={
                key: self.filter_checkboxes[key].isChecked()
                for key, _label in event_type_options()
                if key in self.filter_checkboxes
            },
            candidate_thresholds={
                key: widget.value()
                for key, widget in {
                    "player_incident": self.threshold_player_incident,
                    "offtrack": self.threshold_offtrack,
                    "spin": self.threshold_spin,
                    "near_miss": self.threshold_nearmiss,
                }.items()
                if key in DEFAULT_CANDIDATE_THRESHOLDS
            },
            scan_sessions_mode=self._scan_sessions_mode,
            scan_session_nums=sorted(self._selected_scan_session_nums()),
            autoscroll_enabled=self.chk_autoscroll.isChecked(),
        )

    def _save_settings(self, announce: bool = True) -> None:
        self._persist_settings(self._settings_from_ui(), announce)

    def _save_advanced_view_state(self) -> None:
        """Persist the two Advanced strip flags even during a Recording run.

        Ordinary autosave skips writes while a run is active so locked
        settings cannot change mid-flight. View state is the deliberate
        exception: build it from the loaded snapshot instead of the widgets so
        a mid-run toggle never carries ordinary programmatic edits with it.
        """
        if self._loading_settings:
            return
        settings = replace(
            self._current_settings,
            candidate_advanced_expanded=self.candidate_advanced_toggle.isChecked(),
            overlay_advanced_expanded=self.overlay_advanced_toggle.isChecked(),
        )
        self._persist_settings(settings, announce=False)

    def _save_drawer_view_state(self) -> None:
        """Persist review-toolbar view state, including during a Recording run.

        These controls only choose what the reviewer sees; they must not carry
        locked ordinary settings into a mid-run save.
        """

        if self._loading_settings:
            return
        settings = replace(
            self._current_settings,
            event_types_expanded=self.event_types_toggle.isChecked(),
            drivers_expanded=self.drivers_toggle.isChecked(),
            hide_excluded=self.hide_excluded_toggle.isChecked(),
        )
        self._persist_settings(settings, announce=False)

    def _persist_settings(self, settings: AppSettings, announce: bool) -> None:
        try:
            self.settings_store.save(settings)
            self._current_settings = settings
            self._save_error_reported = False
            if announce:
                self._log(f"Settings saved to {self.settings_store.path}")
        except OSError as exc:
            message = f"ERROR: Could not save settings: {exc}"
            if self._save_error_reported:
                # Autosave runs on every edit; keep later failures visible in
                # the log without stacking blocking dialogs.
                self._log(message)
            else:
                self._show_error(f"Could not save settings: {exc}")
            self._save_error_reported = True

    def _queue_save_settings(self, *_args) -> None:
        """Persist a user edit immediately, unless settings are being loaded or a Recording run is active."""

        if self._loading_settings or self._activity == "record":
            return
        self._save_settings(announce=False)

    def _on_overlay_enabled_toggled(self, *_args) -> None:
        self._queue_save_settings()
        self._update_controls()

    def _log(self, message: str) -> None:
        self.log.append(message)

    def _show_error(self, message: str) -> None:
        self._log("ERROR: " + message)
        QMessageBox.warning(self, "irHighlights", message)

    def _browse_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Choose output folder", self.output.text())
        if path:
            self.output.setText(path)

    def _browse_video_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Choose iRacing native video folder", self.video_dir.text()
        )
        if path:
            self.video_dir.setText(path)

    def _browse_fonts_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Choose folder containing overlay fonts", self.overlay_fonts_dir.text()
        )
        if path:
            self.overlay_fonts_dir.setText(path)

    def _start_preflight(self) -> None:
        if self._activity:
            return
        self._begin_activity("preflight")
        self._iracing_ready = False
        self.connection_status.setText("Checking iRacing…")
        self._set_connection_state("checking")
        self._update_controls()
        self.preflight_worker = PreflightWorker(self.video_dir.text().strip())
        self.preflight_worker.status.connect(self._log)
        self.preflight_worker.checked.connect(self._preflight_checked)
        self.preflight_worker.error.connect(self._preflight_error)
        self.preflight_worker.finished.connect(lambda: self._finish_activity("preflight"))
        self.preflight_worker.start()

    @staticmethod
    def _camera_group_value(combo: QComboBox) -> int:
        data = combo.currentData()
        if data is not None:
            try:
                return max(1, int(data))
            except (TypeError, ValueError):
                pass
        text = combo.currentText().strip()
        digits = "".join(ch for ch in text if ch.isdigit())
        if digits:
            try:
                return max(1, int(digits))
            except ValueError:
                pass
        return 1

    def _on_incident_group_activated(self, index: int) -> None:
        name = self.camera_group_combo.itemData(index, CAMERA_GROUP_NAME_ROLE)
        self._camera_group_name = str(name).strip() if isinstance(name, str) else ""

    def _on_incident_group_edited(self, text: str) -> None:
        current = self.camera_group_combo.itemText(self.camera_group_combo.currentIndex())
        if text.strip() != current.strip():
            self._camera_group_name = ""

    def _set_camera_group_options(self, combo: QComboBox, selected_group: int) -> None:
        combo.blockSignals(True)
        combo.clear()
        selected_group = max(1, int(selected_group))
        groups = self._camera_groups or []
        seen: set[int] = set()
        for group in groups:
            try:
                group_num = max(1, int(group.get("group_num", 0)))
            except (TypeError, ValueError):
                continue
            if group_num in seen:
                continue
            seen.add(group_num)
            name = str(group.get("name") or "").strip()
            label = f"{group_num}: {name}" if name else f"Group {group_num}"
            combo.addItem(label, group_num)
            combo.setItemData(combo.count() - 1, name, CAMERA_GROUP_NAME_ROLE)
        if selected_group not in seen:
            combo.addItem(f"Group {selected_group} (manual)", selected_group)
            combo.setItemData(combo.count() - 1, "", CAMERA_GROUP_NAME_ROLE)
        idx = combo.findData(selected_group)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def _sync_incident_camera_fields(self) -> None:
        self._camera_group_value(self.camera_group_combo)

    def _sync_race_start_camera_fields(self) -> None:
        self._camera_group_value(self.race_start_camera_combo)

    def _apply_camera_groups(self, groups: list[dict[str, object]]) -> None:
        if not isinstance(groups, list):
            return
        normalized: list[dict[str, object]] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            try:
                group_num = int(group.get("group_num", 0))
            except (TypeError, ValueError):
                continue
            if group_num < 1:
                continue
            normalized.append(
                {
                    "group_num": group_num,
                    "name": str(group.get("name") or "").strip(),
                }
            )
        normalized.sort(key=lambda item: int(item["group_num"]))
        self._camera_groups = normalized
        incident_group = resolve_camera_group_number(
            normalized,
            self._camera_group_name,
            self._camera_group_value(self.camera_group_combo),
        )
        self._set_camera_group_options(self.camera_group_combo, incident_group)
        self._set_camera_group_options(
            self.race_start_camera_combo, self._camera_group_value(self.race_start_camera_combo)
        )
        if normalized:
            self._log(f"Loaded {len(normalized)} camera group(s) from iRacing.")

    @staticmethod
    def _is_race_session_option(option: dict[str, object]) -> bool:
        session_type = str(option.get("session_type") or "").lower()
        session_name = str(option.get("session_name") or "").lower()
        combined = f"{session_type} {session_name}"
        return "race" in combined or "heat" in combined or "feature" in combined

    def _current_scan_session_default(self, options: list[dict[str, object]]) -> set[int]:
        available = {int(opt["num"]) for opt in options if isinstance(opt.get("num"), int)}
        current = self._current_replay_session_num
        if current is not None and current in available:
            return {current}
        if len(available) == 1:
            return set(available)
        return set()

    def _default_scan_sessions(self, options: list[dict[str, object]]) -> set[int]:
        return self._current_scan_session_default(options)

    def _apply_session_options(self, options: list[dict[str, object]]) -> None:
        normalized: list[dict[str, object]] = []
        for option in options:
            if not isinstance(option, dict):
                continue
            try:
                num = int(option.get("num"))
            except (TypeError, ValueError):
                continue
            normalized.append(
                {
                    "num": num,
                    "session_type": str(option.get("session_type") or "").strip(),
                    "session_name": str(option.get("session_name") or "").strip(),
                    "label": str(option.get("label") or f"S{num}").strip(),
                }
            )
        normalized.sort(key=lambda item: int(item["num"]))
        self._session_options = normalized
        self._rebuild_session_checkboxes()

    def _rebuild_session_checkboxes(self) -> None:
        # Old checkboxes must not stay in the settings-control list.
        for checkbox in self._session_checkboxes.values():
            if checkbox in self._settings_controls:
                self._settings_controls.remove(checkbox)
        while self.sessions_row.count():
            item = self.sessions_row.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        recording = self._activity == "record"
        self._session_checkboxes = {}
        options = self._session_options
        if not options:
            self.sessions_placeholder = QLabel(
                "Load an iRacing replay and click Check iRacing to list sessions."
            )
            self.sessions_placeholder.setWordWrap(True)
            self.sessions_row.addWidget(self.sessions_placeholder)
            self.sessions_row.addStretch()
            self.sessions_current_btn.setEnabled(False)
            self.sessions_all_btn.setEnabled(False)
            return

        available_nums = [int(opt["num"]) for opt in options if isinstance(opt.get("num"), int)]
        available_set = set(available_nums)
        if self._scan_sessions_mode == "all":
            selected = set(available_nums)
        elif self._scan_sessions_mode == "custom":
            selected = {n for n in self._scan_session_nums if n in available_set}
            if not selected:
                selected = self._current_scan_session_default(options)
                self._scan_sessions_mode = "current"
        else:
            selected = self._current_scan_session_default(options)
            self._scan_sessions_mode = "current"
        self._scan_session_nums = sorted(selected)

        for option in options:
            num = int(option["num"])
            checkbox = QCheckBox(str(option.get("label") or f"S{num}"))
            checkbox.setChecked(num in selected)
            checkbox.toggled.connect(self._on_session_checkbox_toggled)
            checkbox.toggled.connect(self._queue_save_settings)
            checkbox.setEnabled(not recording)
            self.sessions_row.addWidget(checkbox)
            self._session_checkboxes[num] = checkbox
            self._settings_controls.append(checkbox)
        self.sessions_row.addStretch()
        self.sessions_current_btn.setEnabled(not recording)
        self.sessions_all_btn.setEnabled(not recording)

    def _on_session_checkbox_toggled(self, _checked: bool) -> None:
        self._scan_sessions_mode = "custom"
        self._scan_session_nums = sorted(self._selected_scan_session_nums())

    def _selected_scan_session_nums(self) -> set[int]:
        if self._session_checkboxes:
            return {num for num, cb in self._session_checkboxes.items() if cb.isChecked()}
        return set(self._scan_session_nums)

    def _set_session_selection(self, nums: set[int], mode: str) -> None:
        self._scan_sessions_mode = mode
        self._scan_session_nums = sorted(nums)
        for num, checkbox in self._session_checkboxes.items():
            checkbox.blockSignals(True)
            checkbox.setChecked(num in nums)
            checkbox.blockSignals(False)
        self._queue_save_settings()

    def _select_current_session(self) -> None:
        current = self._current_replay_session_num
        nums = {current} if current is not None else self._default_scan_sessions(self._session_options)
        self._set_session_selection(nums, "current")

    def _select_all_sessions(self) -> None:
        nums = {int(opt["num"]) for opt in self._session_options if isinstance(opt.get("num"), int)}
        self._set_session_selection(nums, "all")

    def _refresh_camera_groups(self) -> None:
        gateway = None
        try:
            gateway = IRacingGateway()
            gateway.connect()
            groups = gateway.camera_groups()
            self._apply_camera_groups(groups)
            if not groups:
                self._log("No camera groups were returned by iRacing; keeping manual group entry.")
        except Exception as exc:
            self._show_error(str(exc))
        finally:
            if gateway is not None:
                try:
                    gateway.close()
                except Exception:
                    pass

    def _current_replay_state(self):
        gateway = None
        try:
            gateway = IRacingGateway()
            gateway.connect()
            return gateway.replay_state()
        except Exception as exc:
            self._show_error(str(exc))
            return None
        finally:
            if gateway is not None:
                try:
                    gateway.close()
                except Exception:
                    pass

    def _mark_race_start(self) -> None:
        state = self._current_replay_state()
        if state is None or not state.has_replay:
            self._show_error("No replay is loaded in iRacing.")
            return
        self._manual_race_start = ManualRaceStart(
            frame=state.frame,
            session_num=state.session_num,
            session_time=state.session_time,
        )
        self.race_start_status.setText(f"Manual race start: frame {state.frame:,}, session {state.session_num}")
        self._log(f"Marked race start at frame {state.frame:,}.")

    def _mark_race_corner(self) -> None:
        state = self._current_replay_state()
        if state is None or not state.has_replay:
            self._show_error("No replay is loaded in iRacing.")
            return
        self._manual_race_corner = ManualRaceCorner(frame=state.frame)
        self.race_start_status.setText(f"Manual first corner: frame {state.frame:,}")
        self._log(f"Marked first corner/handoff at frame {state.frame:,}.")

    def _clear_race_marks(self) -> None:
        self._manual_race_start = None
        self._manual_race_corner = None
        self.race_start_status.setText("No race start marks")
        self._log("Cleared manual race start/corner marks.")

    def _start_race_start_scan(self) -> None:
        if self._activity:
            return
        if not self._discovery_ready():
            self._show_error(self._discovery_unavailable_reason())
            return
        if not self.race_start_enabled.isChecked():
            self._show_error("Race start event is disabled in settings.")
            return
        self._save_settings(announce=False)
        self._begin_activity("race_start")
        self.progress.setRange(0, 0)
        self.connection_status.setText("Detecting race start…")
        self.race_start_scanner = RaceStartScanner(
            pre_roll=self.pre.value(),
            post_roll=self.post.value(),
            auto_detect=self.race_start_auto_detect.isChecked(),
            manual_start=self._manual_race_start,
            manual_corner=self._manual_race_corner,
            camera_group=self._camera_group_value(self.race_start_camera_combo),
            camera_index=self.race_start_camera_index.value(),
            handoff="incident_auto_shot",
        )
        self.race_start_scanner.status.connect(self._log)
        self.race_start_scanner.progress.connect(self._race_start_progress)
        self.race_start_scanner.incident_found.connect(self._add_event)
        self.race_start_scanner.error.connect(self._race_start_error)
        self.race_start_scanner.scan_complete.connect(self._race_start_complete)
        self.race_start_scanner.finished_scan.connect(lambda: self._finish_activity("race_start"))
        self.race_start_scanner.start()

    def _race_start_progress(self, count: int, _limit: int) -> None:
        self._log(f"Collected {count} Race start sample(s)…")

    def _race_start_error(self, message: str) -> None:
        self.connection_status.setText("Race start scan failed")
        self._show_error(message)

    def _race_start_complete(self, result: object) -> None:
        events = result[0] if isinstance(result, tuple) and result else result
        if isinstance(events, list):
            for event in events:
                if isinstance(event, Incident):
                    self._add_event(event)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self.connection_status.setText("Race start ready")

    def _preflight_checked(self, report: object) -> None:
        details = report if isinstance(report, dict) else {}
        self._iracing_ready = bool(details.get("connected"))
        session_num = details.get("session_num")
        try:
            self._current_replay_session_num = int(session_num)
        except (TypeError, ValueError):
            self._current_replay_session_num = None
        if details.get("vidcap_enabled") is False:
            self.connection_status.setText("iRacing connected • native capture disabled")
        elif details.get("replay_loaded"):
            self.connection_status.setText("iRacing connected • replay loaded")
        else:
            self.connection_status.setText("iRacing connected • load a replay")
        self._set_connection_state(
            "connected" if self._iracing_ready else "unavailable"
        )
        track = str(details.get("track_name") or "").strip()
        self.detected_track.setText(f"Detected: {track}" if track else "Detected: —")
        video = details.get("video_dir")
        if video:
            self._log(f"Native video folder: {video}")
        if details.get("vidcap_active"):
            self._log("iRacing is already recording a native video clip.")
        camera_groups = details.get("camera_groups")
        if isinstance(camera_groups, list):
            self._apply_camera_groups(camera_groups)
        sessions = details.get("sessions")
        if isinstance(sessions, list):
            self._apply_session_options(sessions)
        # The full driver list belongs to the loaded replay, not to discovery.
        # Fetch it as soon as preflight reports a replay, before any scan runs.
        names = (
            _fetch_driver_names(self._log)
            if self._iracing_ready and details.get("replay_loaded")
            else {}
        )
        self._refresh_driver_inventory(names)
        self._rebuild_event_table()
        # A refreshed inventory can change an existing Event's driver identity,
        # so re-decide Include before refreshing visibility and the count.
        self._reapply_driver_filter()

    def _preflight_error(self, message: str) -> None:
        self._iracing_ready = False
        self._current_replay_session_num = None
        self._refresh_driver_inventory({})
        self.connection_status.setText("iRacing unavailable — click Check iRacing before discovery or recording")
        self._set_connection_state("unavailable")
        self._update_controls()
        self._show_error(message)

    def _on_clear_events(self) -> None:
        if self._activity:
            return
        count = len(self.incidents)
        self._clear_events()
        self._log(f"Cleared {count} Event{'s' if count != 1 else ''} from the review table.")

    def _clear_events(self) -> None:
        previous_guard = self._updating_table
        self._updating_table = True
        try:
            self.detector = self._new_detector()
            self.incidents.clear()
            self._events_by_id.clear()
            self._row_by_event_id.clear()
            self.table.setRowCount(0)
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
        finally:
            self._updating_table = previous_guard
        self._update_controls()

    def _rebuild_event_table(self) -> None:
        self._updating_table = True
        try:
            self.table.setRowCount(0)
            self._row_by_event_id.clear()
            # The review table shows every discovered Event; discovery-side
            # session scoping decides what to scan, never what to display.
            for event in self.incidents:
                row = self.table.rowCount()
                # setCellWidget does not grow the table, so the Include box
                # needs a real row before the rest of the cells are populated.
                self.table.insertRow(row)
                self._insert_event_row(row, event)
        finally:
            self._updating_table = False
        self._update_controls()

    def _selected_session_nums_for_scan(self) -> set[int] | None:
        if self._session_options:
            selected = self._selected_scan_session_nums()
            if not selected:
                current = self._current_replay_session_num
                available = {int(opt["num"]) for opt in self._session_options if isinstance(opt.get("num"), int)}
                if current is not None and current in available:
                    selected = {current}
                    self._set_session_selection(selected, "current")
                else:
                    self._show_error("Select at least one session to scan.")
                    return None
            return selected
        if self._current_replay_session_num is not None:
            return {self._current_replay_session_num}
        return None

    def _start_official_scan(self) -> None:
        if self._activity:
            return
        if not self._discovery_ready():
            self._show_error(self._discovery_unavailable_reason())
            return
        selected_sessions = self._selected_session_nums_for_scan()
        if selected_sessions is None and self._session_options:
            return
        self._save_settings(announce=False)
        self._official_markers_accepted = 0
        # Marker metadata names only the camera car; the map lets a near-miss's
        # second car be seeded into the editable Drivers cell.
        self._driver_names = _fetch_driver_names(self._log)
        self._begin_activity("official")
        self.connection_status.setText("Finding replay markers…")
        self.progress.setRange(0, 0)
        self._log(
            "Scanning for replay markers. iRacing must have this replay loaded and be out of the car."
        )
        self.scanner = ReplayMarkerScan(selected_session_nums=selected_sessions)
        self.scanner.marker_found.connect(self._official_marker_found)
        self.scanner.completed.connect(self._official_scan_complete)
        self.scanner.start()

    def _official_marker_found(self, event: Incident) -> None:
        """Add an accepted Replay marker as soon as the scan emits it."""

        self._official_markers_accepted += 1
        self._add_event(event)
        self._log(f"Found {self._official_markers_accepted} replay marker(s)…")

    def _official_scan_complete(self, result: ReplayMarkerScanResult) -> None:
        # Accepted Events were already added on marker_found. This single
        # completion record reports how the scan stopped and never re-adds one.
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        stop_reason = result.stop_reason
        self.connection_status.setText(
            _OFFICIAL_SCAN_STATUS.get(stop_reason, "Replay marker scan failed")
        )
        if stop_reason == STOP_CANCELLED:
            # Markers accepted before the stop request stay in the review table.
            self._log(
                f"Replay marker scan cancelled. Kept {len(self.incidents)} event(s) found before stopping."
            )
        elif stop_reason == STOP_ERROR:
            self._show_error(result.error or "Replay marker scan failed.")
        else:
            self._log(
                f"Replay marker scan complete. Found {len(self.incidents)} event(s); "
                "review selections before recording."
            )
        self._finish_activity("official")

    def _start_hint_scan(self) -> None:
        if self._activity:
            return
        if not self._discovery_ready():
            self._show_error(self._discovery_unavailable_reason())
            return
        selected_sessions = self._selected_session_nums_for_scan()
        if selected_sessions is None and self._session_options:
            return
        self._save_settings(announce=False)
        self._driver_names = _fetch_driver_names(self._log)
        self.detector = self._new_detector(self._driver_names)
        self._hint_scan_failed = False
        self._begin_activity("hints")
        self.progress.setRange(0, 0)
        self.connection_status.setText("Scanning for candidates…")
        self._log(
            "Scanning the replay from the start for candidates. "
            "This can take approximately the replay duration."
        )
        self.hint_scanner = TelemetryHintScanner(
            playback_speed=HINT_SCAN_PLAYBACK_SPEED,
            selected_session_nums=selected_sessions,
        )
        self.hint_scanner.status.connect(self._log)
        self.hint_scanner.sample_ready.connect(self._on_telemetry_sample)
        self.hint_scanner.error.connect(self._hint_scan_error)
        self.hint_scanner.finished_scan.connect(self._hint_scan_finished)
        self.hint_scanner.start()

    def _on_telemetry_sample(self, sample: object) -> None:
        old_count = len(self.detector.events)
        self.detector.feed(sample)  # type: ignore[arg-type]
        for event in self.detector.events[old_count:]:
            self._add_event(event)
        try:
            total = sample.frame + sample.frame_end  # type: ignore[attr-defined]
            if total > 0:
                self.progress.setRange(0, 100)
                self.progress.setValue(max(0, min(100, round(100 * sample.frame / total))))  # type: ignore[attr-defined]
        except Exception:
            pass

    def _hint_scan_error(self, message: str) -> None:
        self._hint_scan_failed = True
        self.connection_status.setText("Candidate scan failed")
        self._show_error(message)

    def _hint_scan_finished(self) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        if not self._hint_scan_failed:
            self.connection_status.setText("Event review ready")
            self._log(
                "Candidate scan complete. Candidates may be false positives; "
                "review them before recording."
            )
        self._finish_activity("hints")

    def _filter_key(self, event: Incident) -> str:
        if event.source == "Race start detector" or event.kind == "Race start":
            return "race_start"
        if event.source == "iRacing replay marker":
            return "replay_marker"
        if event.kind == "Player incident count":
            return "player_incident"
        if event.kind == "Spin":
            return "spin"
        if event.kind == "Off-track":
            return "offtrack"
        if event.kind == "Near-miss candidate":
            return "near_miss"
        return "replay_marker"

    def _enabled_for(self, event: Incident) -> bool:
        key = self._filter_key(event)
        checkbox = self.filter_checkboxes.get(key)
        return checkbox.isChecked() if checkbox is not None else True

    def _event_driver_keys(self, event: Incident) -> list[tuple[int, str]]:
        """Reported car-index/name identities of an Event's drivers.

        The user-editable Drivers cell is never a key. A driver whose name was
        not reported cannot be excluded, so it contributes no key and cannot
        veto inclusion.
        """

        def reported_name(car_index: int | None, fallback: str = "") -> str | None:
            if car_index is None:
                return None
            name = self._driver_names.get(int(car_index))
            if isinstance(name, str) and name.strip():
                return name
            matches = [
                driver_name
                for (index, driver_name) in self.driver_inventory
                if index == int(car_index)
            ]
            if len(matches) == 1:
                return matches[0]
            return fallback if fallback.strip() else None

        keys: list[tuple[int, str]] = []
        primary = reported_name(event.car_idx, event.driver_name)
        if primary is not None and event.car_idx is not None:
            keys.append((int(event.car_idx), primary))
        secondary = reported_name(event.car_idx_b)
        if secondary is not None and event.car_idx_b is not None:
            keys.append((int(event.car_idx_b), secondary))
        return keys

    def _included_event(self, event: Incident) -> bool:
        """The single inclusion predicate shared by all Events.

        An Event is included when its Event type is enabled and it has no
        known driver identity or at least one of its drivers is selected.
        """

        if not self._enabled_for(event):
            return False
        keys = self._event_driver_keys(event)
        return not keys or any(self.driver_inventory.get(key, True) for key in keys)

    def _reapply_inclusion(self, key: str | None = None) -> None:
        """Re-decide Include on existing Events, optionally one Event type.

        Only ``include`` and its row emphasis change: identity, Drivers edits
        and every run-owned field stay as they were. Later Events inherit the
        current filter and driver selection through ``_included_event``.
        """

        for event in self.incidents:
            if key is not None and self._filter_key(event) != key:
                continue
            included = self._included_event(event)
            event.include = included
            self._set_event_checkbox(event, included)
            self._apply_row_emphasis(event, included)
        self._update_controls()

    def _reapply_driver_filter(self) -> None:
        """Re-decide Include on existing Events without rescanning the replay."""

        self._reapply_inclusion()

    def _apply_review_filter(self, key: str) -> None:
        """Re-decide Include on existing Events of one Review filter type."""

        if self._loading_settings:
            return
        self._reapply_inclusion(key)

    def _on_event_include_changed(self, event: Incident, checked: bool) -> None:
        """One row's Include edit updates its emphasis, visibility, count and Record."""

        event.include = bool(checked)
        self._apply_row_emphasis(event, event.include)
        self._apply_row_visibility(event)
        self._update_controls()

    def _set_event_checkbox(self, event: Incident, checked: bool) -> None:
        row = self._row_by_event_id.get(event.event_id)
        if row is None:
            return
        checkbox = self.table.cellWidget(row, 0)
        if isinstance(checkbox, QCheckBox):
            checkbox.blockSignals(True)
            checkbox.setChecked(checked)
            checkbox.blockSignals(False)
        self._apply_row_visibility(event)

    def _apply_row_emphasis(self, event: Incident, included: bool) -> None:
        """Dim every cell (and the Include box) of an excluded Event's row.

        Re-including restores the normal per-column colors, so a Candidate's
        Severity and an Event's Status keep their own coding. This method only
        changes emphasis; row visibility follows Hide excluded through
        ``_apply_row_visibility``, and excluded Events keep their rows.
        """

        row = self._row_by_event_id.get(event.event_id)
        if row is None:
            return
        # setForeground emits itemChanged; guard it so a color refresh is not
        # mistaken for a user edit to the Drivers cell.
        previous_guard = self._updating_table
        self._updating_table = True
        try:
            for column in range(self.table.columnCount()):
                cell = self.table.item(row, column)
                if cell is None:
                    continue
                color = None
                if not included:
                    color = QColor(EXCLUDED_TEXT_HEX)
                elif column == 6:
                    color = self._severity_color(event.severity)
                elif column == 8:
                    color = self._status_color(event.recording_status)
                if color is None:
                    cell.setData(Qt.ItemDataRole.ForegroundRole, None)
                else:
                    cell.setForeground(QBrush(color))
        finally:
            self._updating_table = previous_guard

        checkbox = self.table.cellWidget(row, 0)
        if isinstance(checkbox, QCheckBox):
            checkbox.setProperty("excluded", not included)
            checkbox.setStyleSheet(
                f"QCheckBox {{ color: {EXCLUDED_TEXT_HEX}; }}" if not included else ""
            )
            checkbox.style().unpolish(checkbox)
            checkbox.style().polish(checkbox)

    @staticmethod
    def _evidence_text(event: Incident) -> str:
        """Marker descriptions only repeat the marker/frame, so show no evidence."""

        if event.source == "iRacing replay marker":
            return "—"
        return event.description

    def _is_duplicate_event(self, event: Incident) -> bool:
        """Collapse repeat telemetry hints onto an event already in the list.

        Official replay markers are authoritative: every marker is kept, even
        when two markers are close in time/frame and share a car. A hint is
        only collapsed when both events have a known, matching car index; an
        unknown car index is never assumed to be the same car.
        """

        if event.source in {"iRacing replay marker", "Race start detector"}:
            return False

        for existing in self.incidents:
            if existing.source == "Race start detector":
                continue
            if (
                existing.session_num is not None
                and event.session_num is not None
                and existing.session_num != event.session_num
            ):
                continue
            frame_match = (
                event.frame is not None
                and existing.frame is not None
                and abs(event.frame - existing.frame) <= 60
            )
            time_match = abs(event.time - existing.time) <= 2.0
            if not (frame_match or time_match):
                continue
            # Covers hints repeating another hint and hints repeating an
            # official marker; both car indexes must be known and agree.
            if (
                existing.car_idx is not None
                and event.car_idx is not None
                and existing.car_idx == event.car_idx
            ):
                return True
        return False

    def _driver_names_text(self, event: Incident) -> str:
        """Seed the editable cell from saved names and known car indexes."""

        names = [name.strip() for name in (event.driver_names or []) if name and name.strip()]
        # A user-cleared cell stays clear; do not re-seed it from the camera
        # driver or the second car's index.
        if event.drivers_edited:
            return ", ".join(names)
        camera_driver = (event.driver_name or "").strip()
        if not names and camera_driver:
            names = [camera_driver]
        if event.car_idx_b is not None and event.car_idx_b >= 0:
            other = str(self._driver_names.get(event.car_idx_b, "")).strip()
            if other and other not in names:
                names.append(other)
        return ", ".join(names)

    def _on_driver_names_changed(self, item: QTableWidgetItem) -> None:
        """Persist only user edits in the Drivers column to the incident."""

        if self._updating_table or item.column() != 3:
            return
        row_item = self.table.item(item.row(), 1)
        if row_item is None:
            return
        event = self._events_by_id.get(str(row_item.data(Qt.ItemDataRole.UserRole)))
        if event is None:
            return
        names = [part.strip() for part in item.text().split(",") if part.strip()]
        event.drivers_edited = True
        if names != event.driver_names:
            event.driver_names = names

    @staticmethod
    def _event_order_key(event: Incident) -> tuple[int, int]:
        """Replay position shared with the recorder (see ``replay_order_key``)."""

        return replay_order_key(event)

    @staticmethod
    def _provenance_text(event: Incident) -> str:
        """Provenance is shown for every Event; unknown values are not guessed."""

        return provenance_label(event.provenance)

    @staticmethod
    def _severity_text(event: Incident) -> str:
        """Only Candidates carry severity; others show a neutral placeholder."""

        return str(event.severity or "").strip() or "—"

    def _add_event(self, event: Incident) -> None:
        reviewed = self._events_by_id.get(event.event_id)
        if reviewed is not None:
            # Stable identity: the Event already in the review table wins. Keep
            # that object (and its row) rather than substituting the fresh scan
            # result, so user-owned include / driver_names / drivers_edited
            # survive and run-owned recording_status / output_path are not
            # clobbered.
            return
        if self._is_duplicate_event(event):
            self._log("Skipped duplicate event near replay frame "
                      f"{event.frame if event.frame is not None else 'unknown'}.")
            return
        # A new Event starts from the current source toggle; it never rewrites
        # the review decision on an Event that is already in the table.
        event.include = event.include and self._included_event(event)
        keys = [self._event_order_key(existing) for existing in self.incidents]
        # bisect_right keeps events with the same replay position in the order
        # they were discovered, so equal keys never reorder earlier rows.
        insert_at = bisect_right(keys, self._event_order_key(event))
        self.incidents.insert(insert_at, event)
        self._events_by_id[event.event_id] = event

        self.table.insertRow(insert_at)
        self._insert_event_row(insert_at, event)
        self._row_by_event_id = {
            incident.event_id: index
            for index, incident in enumerate(self.incidents)
            if self.table.item(index, 1) is not None
        }
        self._update_controls()
        self._follow_event_activity(event)

    def _follow_event_activity(self, event: Incident) -> None:
        """Bring the latest visible Event activity into view without changing its data."""

        if not self.chk_autoscroll.isChecked():
            return
        row = self._row_by_event_id.get(event.event_id)
        if row is None or self.table.isRowHidden(row):
            return
        item = self.table.item(row, 1)
        if item is not None:
            self.table.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)

    def _insert_event_row(self, row: int, event: Incident) -> None:
        checkbox = QCheckBox()
        checkbox.setChecked(event.include)
        # Include is the Recording run's selection; the handler also refreshes
        # row emphasis, the live count and the enabled actions.
        checkbox.stateChanged.connect(
            lambda state, current=event: self._on_event_include_changed(current, bool(state))
        )
        self.table.setCellWidget(row, 0, checkbox)

        frame_item = QTableWidgetItem(f"{event.frame:,}" if event.frame is not None else "Approx.")
        frame_item.setData(Qt.ItemDataRole.UserRole, event.event_id)
        self.table.setItem(row, 1, frame_item)
        replay_time = (
            f"S{event.session_num} • {event.time:,.2f}s"
            if event.session_num is not None
            else f"{event.time:,.2f}s"
        )
        self.table.setItem(row, 2, QTableWidgetItem(replay_time))
        # Programmatic population must not be mistaken for a user edit.
        self._updating_table = True
        try:
            self.table.setItem(row, 3, QTableWidgetItem(self._driver_names_text(event)))
        finally:
            self._updating_table = False
        self.table.setItem(row, 4, QTableWidgetItem(event.kind))
        self.table.setItem(row, 5, QTableWidgetItem(self._provenance_text(event)))
        sev_item = QTableWidgetItem(self._severity_text(event))
        sev_color = self._severity_color(event.severity)
        if sev_color is not None:
            sev_item.setForeground(QBrush(sev_color))
        self.table.setItem(row, 6, sev_item)
        self.table.setItem(row, 7, QTableWidgetItem(self._evidence_text(event)))
        status_item = QTableWidgetItem(event.recording_status)
        status_color = self._status_color(event.recording_status)
        if status_color is not None:
            status_item.setForeground(QBrush(status_color))
        self.table.setItem(row, 8, status_item)
        # Apply edit flags after every item exists: a later setItem would
        # otherwise replace a cell and restore its default editable flags.
        self._updating_table = True
        try:
            for column in range(self.table.columnCount()):
                cell = self.table.item(row, column)
                if cell is None:
                    continue
                flags = cell.flags()
                if column == 3:
                    flags |= Qt.ItemFlag.ItemIsEditable
                else:
                    flags &= ~Qt.ItemFlag.ItemIsEditable
                cell.setFlags(flags)
        finally:
            self._updating_table = False
        self._row_by_event_id[event.event_id] = row
        self._apply_row_emphasis(event, event.include)
        self._apply_row_visibility(event)

    @staticmethod
    def _severity_color(severity: str) -> QColor | None:
        value = (severity or "").strip().lower()
        if value in {"official", "high"}:
            return QColor("#e06c75")
        if value in {"medium"}:
            return QColor("#e5c07b")
        if value in {"low"}:
            return QColor("#61afef")
        return None

    @staticmethod
    def _status_color(status: str) -> QColor | None:
        value = (status or "").strip().lower()
        if value == "recorded":
            return QColor("#98c379")
        if value.startswith("recorded ("):
            return QColor("#e5c07b")
        if value in {"failed", "cancelled", "stopped"}:
            return QColor("#e06c75")
        if value in {"no native file detected"}:
            return QColor("#e5c07b")
        if value in {"recording", "seeking", "pending"}:
            return QColor("#61afef")
        return None

    def _refresh_event_row(self, event: Incident) -> None:
        row = self._row_by_event_id.get(event.event_id)
        if row is None:
            return
        item = self.table.item(row, 8)
        if item:
            item.setText(event.recording_status)
        self._set_event_checkbox(event, event.include)
        self._apply_row_emphasis(event, event.include)
        self._follow_event_activity(event)

    def _selected_event(self) -> Incident | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 1)
        if item is None:
            return None
        event_id = item.data(Qt.ItemDataRole.UserRole)
        return self._events_by_id.get(str(event_id))

    def _jump_to_selected(self) -> None:
        if self._activity:
            return
        event = self._selected_event()
        if event is None:
            self._show_error("Select an event first.")
            return
        self._begin_activity("jump")
        self.connection_status.setText("Seeking selected event…")
        self.jump_worker = ReplayJumpWorker(
            event,
            auto_camera=self.auto_camera.isChecked(),
            camera_group=self._camera_group_value(self.camera_group_combo),
            camera_index=self.camera_index.value(),
        )
        self.jump_worker.status.connect(self._log)
        self.jump_worker.done.connect(self._jump_done)
        self.jump_worker.error.connect(self._jump_error)
        self.jump_worker.finished.connect(self._jump_finished)
        self.jump_worker.start()

    def _jump_done(self, _state: object) -> None:
        self.connection_status.setText("Selected event loaded in iRacing")
        self._log("Selected event is ready in iRacing.")
        self._finish_activity("jump")

    def _jump_error(self, message: str) -> None:
        self.connection_status.setText("Could not seek event")
        self._show_error(message)
        self._finish_activity("jump")

    def _jump_finished(self) -> None:
        # A cancelled jump emits only status, so release the busy state here.
        # done/error have already finished it on their paths; the guard avoids
        # doing that work twice.
        if self._activity == "jump":
            self._finish_activity("jump")

    def _start_recording(self) -> None:
        if self._activity:
            return
        if not self._discovery_ready():
            self._show_error(self._discovery_unavailable_reason())
            return
        # Every discovered Event has a row, so the Include checkboxes in the
        # review table are the only selection mechanism for a Recording run.
        selected = [event for event in self.incidents if event.include]
        if not selected:
            self._show_error("Select at least one event to record.")
            return
        self._save_settings(announce=False)
        # Overlay fields are passed from saved settings so the recording worker
        # does not depend on individual GUI widgets.
        overlay_settings = self.settings_store.load()
        # Remember what this run promised so the completion message can say
        # "Final video" or "Native-only (diagnostic)" as appropriate. getattr
        # keeps callers with partial settings doubles working.
        self._record_output_mode = (
            "overlays" if getattr(overlay_settings, "overlay_enabled", False) else "native_only"
        )
        self._record_failed = False
        self._begin_activity("record")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.connection_status.setText("Recording native clips…")
        self._log(
            "Native recording started. Keep the simulator running, out of the car, and avoid changing replay controls."
        )
        self.recorder = NativeRecorder(
            selected,
            self.pre.value(),
            self.post.value(),
            self.output.text().strip(),
            video_dir=self.video_dir.text().strip(),
            auto_camera=self.auto_camera.isChecked(),
            camera_group=self._camera_group_value(self.camera_group_combo),
            camera_index=self.camera_index.value(),
            event_name=overlay_settings.event_name,
            overlay_enabled=overlay_settings.overlay_enabled,
            intro_seconds=overlay_settings.intro_seconds,
            broll_enabled=overlay_settings.broll_enabled,
            broll_camera_group=overlay_settings.broll_camera_group,
            broll_camera_index=overlay_settings.broll_camera_index,
            broll_start_frame=overlay_settings.broll_start_frame,
            broll_seconds=overlay_settings.broll_seconds,
            broll_time_offset=overlay_settings.broll_time_offset,
            leaderboard_enabled=overlay_settings.leaderboard_enabled,
            leaderboard_rows=overlay_settings.leaderboard_rows,
            overlay_font_family=overlay_settings.overlay_font_family,
            overlay_fonts_dir=overlay_settings.overlay_fonts_dir,
            overlay_time_offset=overlay_settings.overlay_time_offset,
            overlay_width=overlay_settings.overlay_width,
            overlay_height=overlay_settings.overlay_height,
            overlay_fps=overlay_settings.overlay_fps,
        )
        self.recorder.status.connect(self._record_status)
        self.recorder.progress.connect(self._record_progress)
        self.recorder.event_done.connect(self._record_event_done)
        self.recorder.error.connect(self._record_error)
        self.recorder.done.connect(self._record_done)
        self.recorder.cancelled.connect(self._record_cancelled)
        self.recorder.finished.connect(self._record_thread_finished)
        self.recorder.start()

    def _record_progress(self, current: int, total: int) -> None:
        self.progress.setValue(round(100 * current / max(1, total)))

    def _record_event_done(self, event: object) -> None:
        if isinstance(event, Incident):
            self._refresh_event_row(event)

    def _record_status(self, message: str) -> None:
        # The status log is authoritative: every worker line is recorded, and
        # an Overlay presentation failure is a run failure, not a skip.
        self._log(message)
        if (
            "Overlay presentation failed" in message
            or "Overlay rendering failed" in message
        ):
            self.connection_status.setText("Recording failed • no Final video")

    def _record_error(self, message: str) -> None:
        self._record_failed = True
        self.connection_status.setText("Recording failed")
        # The status log is authoritative even for a run that fails before any
        # stage reports status. Log once here and show the same text in the
        # dialog; _show_error() would log it a second time.
        self._log("ERROR: " + message)
        QMessageBox.warning(self, "irHighlights", message)

    def _open_path(self, path: str) -> None:
        if not path:
            return
        target = Path(path).expanduser()
        if not target.exists():
            target = target.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _record_done(self, path: str) -> None:
        self.progress.setValue(100)
        if getattr(self, "_record_output_mode", "overlays") == "native_only":
            message = f"Native-only (diagnostic) run complete. Combined video: {path}"
            self.connection_status.setText("Native-only (diagnostic) run complete")
        else:
            message = f"Final video created: {path}"
            self.connection_status.setText("Recording complete • Final video")
        self._log(message)
        self._finish_activity("record")
        # Only a Final video is opened automatically. Native-only mode is a
        # diagnostic run with no Final video, so it leaves the Combined video
        # in place without presenting it (ADR 0002).
        if getattr(self, "_record_output_mode", "overlays") == "overlays":
            self._open_path(path)
        QMessageBox.information(self, "Recording finished", message)

    def _record_cancelled(self, path: str) -> None:
        failed_stage = getattr(self, "_record_failed", False)
        if failed_stage:
            self.connection_status.setText("Recording failed • no Final video")
            self._log("Recording stopped with a failed stage. Preserved output: " + path)
        else:
            self.connection_status.setText("Recording stopped safely")
            self._log("Recording stopped safely. Preserved output: " + path)
        self._finish_activity("record")
        # The preserved output may be a Combined video or just a folder. Only
        # an actual Final video from a successful Overlay stage is presented.
        recorder = getattr(self, "recorder", None)
        final_output = getattr(recorder, "final_output", None)
        if (
            getattr(self, "_record_output_mode", "overlays") == "overlays"
            and final_output
        ):
            self._open_path(str(final_output))
        target = Path(path)
        if failed_stage:
            title = "Recording failed"
            message = f"A promised output stage failed. Preserved output:\n{path}"
        elif target.is_file():
            title = "Recording stopped safely"
            message = f"Video saved to:\n{path}"
        else:
            title = "Recording stopped safely"
            message = f"Completed clips were preserved in:\n{path}"
        QMessageBox.information(self, title, message)

    def _record_thread_finished(self) -> None:
        if self._activity == "record":
            self._finish_activity("record")

    def _begin_activity(self, activity: str) -> None:
        self._activity = activity
        self._stop_requested = False
        self._update_controls()

    def _finish_activity(self, activity: str) -> None:
        if self._activity != activity:
            return
        self._activity = None
        self._update_controls()

    def _discovery_ready(self) -> bool:
        return bool(self._iracing_ready)

    def _discovery_unavailable_reason(self) -> str:
        return "Check iRacing before discovery or recording."

    def _update_filter_count(self) -> None:
        included = sum(1 for event in self.incidents if event.include)
        self.filter_count.setText(f"{included} of {len(self.incidents)} Events included")

    def _update_controls(self) -> None:
        self._update_filter_count()
        self._update_drivers_button()
        busy = self._activity is not None
        recording = self._activity == "record"
        has_included_events = any(event.include for event in self.incidents)
        ready = self._discovery_ready()
        # A Recording run uses the settings captured at its start; edits during
        # the run are locked out and restored when the run finishes.
        for control in self._settings_controls:
            control.setEnabled(not recording)
        for option in self._driver_option_widgets.values():
            option.setEnabled(not recording)
        # B-roll only feeds the Final video's intro. Native-only runs skip that
        # pass, but the saved preference stays intact for later overlay runs.
        # Checked last so the Recording run lock still wins.
        self.broll_enabled.setEnabled(not recording and self.overlay_enabled.isChecked())
        # Quick-select buttons only make sense when sessions are available.
        has_sessions = bool(self._session_options)
        self.sessions_current_btn.setEnabled(has_sessions and not recording)
        self.sessions_all_btn.setEnabled(has_sessions and not recording)
        self.preflight_btn.setEnabled(not busy)
        self.scan_btn.setEnabled(not busy and ready)
        self.hints_btn.setEnabled(not busy and ready)
        self.race_start_scan_btn.setEnabled(not busy and ready)
        self.mark_race_start_btn.setEnabled(not busy and ready)
        self.mark_race_corner_btn.setEnabled(not busy and ready)
        self.clear_race_marks_btn.setEnabled(not busy and ready)
        self.refresh_cameras_btn.setEnabled(not busy and ready)
        self.jump_btn.setEnabled(not busy and self._selected_event() is not None)
        self.record_btn.setEnabled(not busy and ready and has_included_events)
        self.clear_events_btn.setEnabled(not busy and bool(self.incidents))
        # Stop safely applies to whichever operation is active, not just recording.
        self.stop_btn.setEnabled(busy)

    def _stop_all(self) -> None:
        if self._stop_requested:
            return
        self._stop_requested = True
        if self.scanner and self.scanner.isRunning():
            self.scanner.stop()
        if self.hint_scanner and self.hint_scanner.isRunning():
            self.hint_scanner.stop()
        if self.race_start_scanner and self.race_start_scanner.isRunning():
            self.race_start_scanner.stop()
        if self.jump_worker and self.jump_worker.isRunning():
            self.jump_worker.stop()
        if self.recorder and self.recorder.isRunning():
            self.recorder.stop()
        self._log("Stop requested. The active operation will finish safely.")

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API spelling
        self._stop_all()
        workers = (
            self.preflight_worker,
            self.scanner,
            self.hint_scanner,
            self.race_start_scanner,
            self.jump_worker,
            self.recorder,
        )
        active = [worker for worker in workers if worker and worker.isRunning()]
        for worker in active:
            worker.wait(2500)
        if any(worker.isRunning() for worker in active):
            QMessageBox.warning(
                self,
                "Operation still stopping",
                "The active iRacing operation is still stopping safely. Wait a moment and close again.",
            )
            event.ignore()
            return
        self._save_settings(announce=False)
        event.accept()
