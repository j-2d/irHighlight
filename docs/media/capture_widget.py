"""Capture a GUI widget or window with real Windows fonts.

Qt's ``offscreen`` platform plugin has no font database on this project's
supported platform, so widgets grabbed through it show empty boxes where text
should be. This helper removes ``QT_QPA_PLATFORM`` before PySide6 is imported,
shows the real window, and saves the rendered widget after the event loop has
settled.

Examples:

    python docs/media/capture_widget.py --out demo.png --title "Candidate thresholds"
    python docs/media/capture_widget.py --out demo.png --object-name table
    python docs/media/capture_widget.py --out demo.png  # whole window

Verify the result before attaching it to a PR:

    powershell -ExecutionPolicy Bypass -File docs/media/verify_screenshot_text.ps1 -Path demo.png -Expected "Player incident count increase"
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The offscreen plugin has no font database here; it renders text as tofu boxes.
os.environ.pop("QT_QPA_PLATFORM", None)
# Isolate saved settings and folder defaults from the developer's machine.
os.environ["APPDATA"] = tempfile.mkdtemp(prefix="ihr-demo-")
os.environ["USERPROFILE"] = r"C:\Users\Demo"
sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from app.gui.main_window import MainWindow  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="PNG file to write")
    parser.add_argument("--title", help="capture the QGroupBox with this title")
    parser.add_argument("--object-name", help="capture the widget with this objectName")
    parser.add_argument("--width", type=int, default=1600, help="window width (default: 1600)")
    parser.add_argument("--height", type=int, default=1000, help="window height (default: 1000)")
    parser.add_argument(
        "--print-platform",
        action="store_true",
        help="print the effective Qt platform and exit (used by the regression test)",
    )
    return parser


def find_target(window: MainWindow, args: argparse.Namespace) -> QWidget:
    if args.title:
        for widget in window.findChildren(QWidget):
            title = getattr(widget, "title", None)
            if callable(title) and title() == args.title:
                return widget
        raise SystemExit(f"No widget titled {args.title!r} was found")
    if args.object_name:
        widget = window.findChild(QWidget, args.object_name)
        if widget is None:
            raise SystemExit(f"No widget with objectName {args.object_name!r} was found")
        return widget
    return window


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.print_platform:
        app = QApplication.instance() or QApplication([])
        print(QGuiApplication.platformName())
        return
    if args.out is None:
        parser.error("--out is required unless --print-platform is used")
    if args.title and args.object_name:
        parser.error("use --title or --object-name, not both")

    app = QApplication.instance() or QApplication([])
    # No live iRacing session is needed; skip preflight so it cannot open a
    # modal error box or change the captured state.
    MainWindow._start_preflight = lambda self: None  # noqa: SLF001
    window = MainWindow()
    window.show()
    window.raise_()
    window.activateWindow()
    window.resize(args.width, args.height)
    app.processEvents()
    app.processEvents()  # let the native layout and fonts settle

    # Candidate thresholds live inside the collapsed Advanced Options strip;
    # expand it so the demo shows the live limits instead of just the summary.
    window.candidate_advanced_toggle.setChecked(True)
    app.processEvents()

    pixmap = find_target(window, args).grab()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if not pixmap.save(str(args.out), "PNG"):
        raise SystemExit(f"Could not write {args.out}")
    print(f"Wrote {args.out} ({pixmap.width()}x{pixmap.height()})")
    window.close()
    app.processEvents()


if __name__ == "__main__":
    main()
