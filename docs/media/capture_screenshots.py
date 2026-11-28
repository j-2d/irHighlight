"""Regenerate the illustrative screenshots used in README.md.

Run with the project's virtualenv Python:

    .venv/Scripts/python.exe docs/media/capture_screenshots.py

No iRacing session is needed: the event rows are sample data used only to show
the review and recording workflow.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# Isolate saved settings and folder defaults from the developer's machine.
os.environ["APPDATA"] = tempfile.mkdtemp(prefix="ihr-screenshots-")
os.environ["USERPROFILE"] = r"C:\Users\Demo"
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from app.core.models import Incident  # noqa: E402
from app.gui.main_window import MainWindow  # noqa: E402

SAMPLE_EVENTS = [
    (120, 2.0, "", "Race start", "Info", "Race start detector", "Far camera plan"),
    (3240, 54.0, "M. Rivera", "Contact", "official", "iRacing replay marker", ""),
    (8880, 148.0, "J. Okafor", "Spin", "high", "Telemetry heuristic", "Yaw spike off throttle"),
    (14220, 237.0, "T. Chen", "Off-track", "medium", "Telemetry heuristic", "Surface 4 for 1.3 s"),
    (20760, 346.0, "M. Rivera", "Near-miss candidate", "low", "Telemetry heuristic", "0.4 m gap"),
]


def main() -> None:
    output = ROOT / "docs" / "media"
    output.mkdir(parents=True, exist_ok=True)

    app = QApplication.instance() or QApplication([])
    # No live iRacing session is needed; skip the preflight thread entirely so
    # it cannot open a modal error box or overwrite the sample state later.
    MainWindow._start_preflight = lambda self: None
    window = MainWindow()
    window.show()
    app.processEvents()
    app.processEvents()  # let the initial layout settle

    for frame, seconds, driver, kind, severity, source, description in SAMPLE_EVENTS:
        window._add_event(
            Incident(
                time=seconds,
                kind=kind,
                severity=severity,
                description=description,
                frame=frame,
                session_num=1,
                source=source,
                driver_name=driver,
            )
        )
    window.log.clear()
    window.connection_status.setText("Sample data — not iRacing telemetry")
    subtitle = window.findChild(QLabel, "subtitle")
    if subtitle is not None:
        subtitle.setText("Sample data — not iRacing telemetry • illustrative review workflow")
    window.progress.setValue(100)
    window._log(
        "Sample data only. Rows illustrate the review workflow; no iRacing session was scanned."
    )
    window.table.selectRow(2)
    window.resize(1980, 1180)
    app.processEvents()

    for name, pixmap in (
        ("review-window.png", window.grab()),
        ("event-review.png", window.table.grab()),
    ):
        path = output / name
        if not pixmap.save(str(path), "PNG"):
            raise SystemExit(f"Could not write {path}")
        print(f"Wrote {path} ({pixmap.width()}x{pixmap.height()})")


if __name__ == "__main__":
    main()
