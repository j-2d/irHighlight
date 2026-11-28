from __future__ import annotations

import shutil
import sys
from pathlib import Path


def find_ffmpeg() -> str | None:
    """Return a usable ffmpeg executable path, preferring a bundled copy.

    A standalone build drops ``ffmpeg.exe`` next to the executable (or in the
    PyInstaller temp folder). Source checkouts keep using ``PATH``.
    """

    if getattr(sys, "frozen", False):
        candidates: list[Path] = []
        executable = getattr(sys, "executable", None)
        if executable:
            candidates.append(Path(executable).resolve().parent / "ffmpeg.exe")
        bundle_dir = getattr(sys, "_MEIPASS", None)
        if bundle_dir:
            candidates.append(Path(bundle_dir) / "ffmpeg.exe")
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return shutil.which("ffmpeg")
