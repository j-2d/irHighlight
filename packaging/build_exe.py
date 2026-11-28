"""Build the standalone (onedir, windowed) Windows app.

Usage from any directory: python packaging/build_exe.py
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = PROJECT_ROOT / "packaging" / "IRacingHighlightRecorder.spec"
BUILD_DIR = PROJECT_ROOT / "build"
DIST_DIR = PROJECT_ROOT / "dist"
APP_DIR = DIST_DIR / "IRacingHighlightRecorder"
EXE_PATH = APP_DIR / "IRacingHighlightRecorder.exe"
ZIP_PATH = DIST_DIR / "IRacingHighlightRecorder.zip"
LICENSE_DISTRIBUTIONS = ("PySide6", "shiboken6", "pyirsdk", "PyYAML", "PyInstaller")
FFMPEG_SOURCE_URL = "https://www.gyan.dev/ffmpeg/builds/"

README_TEXT = """iRacing Highlight Recorder - standalone Windows build
=====================================================

Run IRacingHighlightRecorder.exe from this folder. PyInstaller 6 keeps most DLLs,
Qt plugins and Python files in the _internal folder; leave _internal beside the
executable and hand out the whole folder as the app. Settings are stored in
%APPDATA%\\iRacing Highlight Recorder\\settings.json, not in this folder.

Recipient requirements:
- iRacing installed and running with the replay already loaded. The app cannot
  open .rpy files itself and needs the SDK connection (stay out of the car).
- Native video capture enabled in iRacing's video settings, with its video
  folder matching the app's "Native video folder" setting.
- Shared-memory telemetry enabled (irsdkEnableMem=1 in
  Documents\\iRacing\\app.ini if connection fails).

FFmpeg is optional. When bundled, ffmpeg.exe is beside the executable. The app
looks for it beside the exe, inside PyInstaller's _MEIPASS folder, and finally on
PATH. If no FFmpeg is found, the individual native clips are preserved.

Licensing: see THIRD_PARTY_NOTICES.md and the license texts in licenses/.
"""

NOTICES_TEXT = """# Third-party notices

Full license texts for the bundled components are in the licenses/ folder.

## PySide6

Copyright (c) The Qt Company Ltd and other contributors.
PySide6 is distributed under the LGPLv3 (GNU Lesser General Public License,
version 3) or a commercial Qt license. The bundled Qt/PySide6 binaries remain
subject to their original license terms. See https://www.qt.io/licensing and the
shipped PySide6 license text in licenses/.

## FFmpeg (only when ffmpeg.exe is bundled)

Copyright (c) the FFmpeg contributors. FFmpeg is licensed under the LGPL or GPL
depending on how the supplied build was configured (see `ffmpeg -version` and
the bundled license text in licenses/). Redistributing a GPL-licensed build
requires compliance with the GPL, including providing the corresponding source
code or a written offer for it. When such a build is bundled,
FFmpeg-SOURCE-OFFER.txt in this folder records the source/download URL and the
obligation. See https://ffmpeg.org/legal.html for background.

## pyirsdk, PyYAML and PyInstaller

These are redistributed under their respective open-source licenses; their
license texts are collected in licenses/ where available.
"""

FFMPEG_SOURCE_OFFER = """FFmpeg source offer / written offer
===================================

The bundled ffmpeg.exe is taken from a GPLv3 FFmpeg build distributed at:
{url}

Under the GPLv3, distributing this binary requires either accompanying it with
the corresponding source code or providing a written offer valid for at least
three years to supply that source to anyone who receives the binary. The URL
above provides the source archives and build instructions; keep that offer and
the FFmpeg license text in licenses/ with the distributed application.
"""


# Run in the selected interpreter: importlib.metadata can read dist-info from
# that environment even when the build driver runs under a different Python.
LICENSE_SNIPPET = """
import importlib.metadata as metadata
import json
import os
import sys

found = []
for name in sys.argv[1:]:
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        continue
    matches = []
    for item in (dist.files or ()):
        basename = str(item).replace(os.sep, "/").rsplit("/", 1)[-1].lower()
        if basename.startswith("license") or basename.startswith("copying"):
            matches.append((basename not in ("license", "copying"), len(basename), basename, item))
    for _, _, _, item in sorted(matches, key=lambda match: match[:3])[:1]:
        path = os.path.abspath(str(dist.locate_file(item)))
        if os.path.isfile(path):
            found.append({"distribution": name, "path": path})
print(json.dumps(found))
"""


class BuildError(RuntimeError):
    """A build-environment problem that the user can fix."""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the standalone Windows IRacingHighlightRecorder app."
    )
    parser.add_argument(
        "--python", default=sys.executable,
        help="Interpreter with PyInstaller and the app requirements "
             "(PySide6, pyirsdk, PyYAML) installed (default: this one).",
    )
    parser.add_argument(
        "--ffmpeg", metavar="PATH",
        help="Explicit ffmpeg.exe to bundle instead of the copy found on PATH.",
    )
    parser.add_argument(
        "--no-ffmpeg", action="store_true",
        help="Build without bundling FFmpeg (recipients with FFmpeg on PATH "
             "still get combined clips).",
    )
    parser.add_argument(
        "--zip", action="store_true",
        help="Also create dist/IRacingHighlightRecorder.zip.",
    )
    return parser.parse_args(argv)


def check_pyinstaller(python: str) -> None:
    try:
        result = subprocess.run(
            [python, "-c", "import PyInstaller; print(PyInstaller.__version__)"],
            capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        raise BuildError(f"Cannot run the selected Python interpreter {python!r}: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(
            f"PyInstaller is not installed in {python!r}.\n"
            f"Install it in that interpreter first, for example:\n"
            f'  "{python}" -m pip install pyinstaller==6.22.3'
        )
    print(f"PyInstaller {result.stdout.strip()} in {python}")


def is_scoop_shim(path: Path) -> bool:
    """Recognise Scoop's tiny launcher shims, including their .shim siblings."""

    parts = [part.lower() for part in path.parent.parts]
    under_scoop = any("scoop" in part for part in parts)
    in_shims = "shims" in parts
    return (under_scoop and in_shims) or path.with_suffix(".shim").is_file()


def scoop_ffmpeg_target() -> Path | None:
    """Ask Scoop for the real FFmpeg executable behind its shim."""

    scoop = shutil.which("scoop")
    if not scoop:
        return None
    try:
        result = subprocess.run(
            [scoop, "which", "ffmpeg"], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        candidate = Path(line.strip().strip('"')).expanduser()
        if candidate.is_file():
            return candidate
    return None


def resolve_ffmpeg(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_dir():
            path = path / "ffmpeg.exe"
        source = f"--ffmpeg {explicit}"
    else:
        found = shutil.which("ffmpeg")
        if not found:
            raise BuildError(
                "FFmpeg was not found on PATH. Install FFmpeg, pass --ffmpeg PATH, "
                "or pass --no-ffmpeg to build without a bundled FFmpeg."
            )
        path = Path(found)
        source = "FFmpeg found on PATH"

    if is_scoop_shim(path):
        print(f"{source} is a Scoop shim; looking up the real target...")
        target = scoop_ffmpeg_target()
        if target is None:
            raise BuildError(
                "Could not resolve the Scoop shim to a real ffmpeg.exe. "
                "Pass --ffmpeg PATH pointing at the actual executable "
                "(for example C:\\Users\\<you>\\scoop\\apps\\ffmpeg\\current\\bin\\ffmpeg.exe)"
                ", or use --no-ffmpeg."
            )
        path = target

    path = path.resolve()
    if not path.is_file():
        raise BuildError(f"FFmpeg does not exist: {path}")
    if path.name.lower() != "ffmpeg.exe":
        raise BuildError(f"Expected an ffmpeg.exe file but got: {path}")
    if is_scoop_shim(path):
        raise BuildError(f"Refusing to bundle the Scoop shim as ffmpeg.exe: {path}")
    return path


def verify_ffmpeg(ffmpeg: Path) -> None:
    """Reject shims and incomplete builds before copying FFmpeg into the app."""

    try:
        result = subprocess.run(
            [str(ffmpeg), "-version"], capture_output=True, text=True,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildError(
            f"Could not run {ffmpeg} -version: {exc}. A DLL-dependent FFmpeg build "
            "may need its companion DLLs (for example avcodec/x264 libraries) "
            "alongside the executable; point --ffmpeg at a complete build."
        ) from exc
    output = result.stdout or ""
    if result.returncode != 0 or "ffmpeg version" not in output.lower():
        raise BuildError(
            f"{ffmpeg} did not report a valid FFmpeg build (exit code "
            f"{result.returncode}; output: {output.strip()[:200]!r}). A "
            "DLL-dependent binary may need extra files from the same build "
            "directory; point --ffmpeg at a complete build."
        )


def safe_license_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "license"


def collect_license_files(python: str) -> list[Path]:
    """Copy the installed distributions' real license texts into licenses/."""

    try:
        result = subprocess.run(
            [python, "-c", LICENSE_SNIPPET, *LICENSE_DISTRIBUTIONS],
            capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        raise BuildError(f"Could not inspect licenses with {python!r}: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(
            f"Could not inspect licenses with {python!r} (exit code "
            f"{result.returncode}): {result.stderr.strip()}"
        )
    entries: list[dict[str, str]] = []
    if result.stdout.strip():
        try:
            entries = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, TypeError) as exc:
            raise BuildError(f"Could not parse license locations from {python!r}: {exc}") from exc

    licenses_dir = APP_DIR / "licenses"
    licenses_dir.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    used_names: set[str] = set()
    for entry in entries:
        source = Path(entry["path"])
        if not source.is_file():
            continue
        base = f"{safe_license_name(entry['distribution'])}-{safe_license_name(source.name)}"
        filename = base
        counter = 2
        while filename.lower() in used_names:
            filename = f"{base}-{counter}"
            counter += 1
        used_names.add(filename.lower())
        destination = licenses_dir / filename
        shutil.copy2(source, destination)
        copied.append(destination)
    if not copied:
        print("Warning: no distribution license texts were found to copy.")
    return copied


def collect_ffmpeg_license(ffmpeg: Path) -> None:
    """Ship the FFmpeg build's own license and a GPLv3 source offer."""

    licenses_dir = APP_DIR / "licenses"
    candidates = [
        ffmpeg.parent / "LICENSE",
        ffmpeg.parent / "LICENSE.txt",
        ffmpeg.parent.parent / "LICENSE",
        ffmpeg.parent.parent / "LICENSE.txt",
    ]
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        raise BuildError(
            f"Could not find the bundled FFmpeg's LICENSE file near {ffmpeg}. "
            "Use --ffmpeg PATH pointing at a complete FFmpeg build whose "
            "LICENSE sits beside ffmpeg.exe or in its parent folder."
        )
    licenses_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, licenses_dir / "FFmpeg-LICENSE.txt")
    (APP_DIR / "FFmpeg-SOURCE-OFFER.txt").write_text(
        FFMPEG_SOURCE_OFFER.format(url=FFMPEG_SOURCE_URL),
        encoding="utf-8",
    )


def write_support_files() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    (APP_DIR / "README.txt").write_text(README_TEXT, encoding="utf-8")
    (APP_DIR / "THIRD_PARTY_NOTICES.md").write_text(NOTICES_TEXT, encoding="utf-8")


def build(args: argparse.Namespace) -> int:
    if args.no_ffmpeg and args.ffmpeg:
        raise BuildError("--ffmpeg and --no-ffmpeg cannot be used together.")
    if not SPEC_PATH.is_file():
        raise BuildError(f"PyInstaller spec is missing: {SPEC_PATH}")

    stale_outputs = (
        ZIP_PATH,
        DIST_DIR / "README.txt",
        DIST_DIR / "THIRD_PARTY_NOTICES.md",
        DIST_DIR / "FFmpeg-SOURCE-OFFER.txt",
    )
    for stale in stale_outputs:
        try:
            stale.unlink(missing_ok=True)
        except OSError as exc:
            raise BuildError(f"Could not remove stale output {stale}: {exc}") from exc

    check_pyinstaller(args.python)
    ffmpeg = resolve_ffmpeg(args.ffmpeg) if not args.no_ffmpeg else None
    if ffmpeg is not None:
        verify_ffmpeg(ffmpeg)

    for folder in (BUILD_DIR, APP_DIR):
        if folder.exists():
            print(f"Cleaning {folder}")
            try:
                shutil.rmtree(folder)
            except OSError as exc:
                raise BuildError(
                    f"Could not clean {folder}: {exc}. Close any program using "
                    "that folder (including a running IRacingHighlightRecorder.exe) "
                    "and try again."
                ) from exc
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    command = [
        args.python, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(DIST_DIR), "--workpath", str(BUILD_DIR), str(SPEC_PATH),
    ]
    print(f"Running: {' '.join(command)}")
    try:
        result = subprocess.run(command, cwd=str(PROJECT_ROOT), check=False)
    except OSError as exc:
        raise BuildError(f"Could not start PyInstaller: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(f"PyInstaller failed with exit code {result.returncode}.")
    if not EXE_PATH.is_file():
        raise BuildError(f"Build finished but the executable is missing: {EXE_PATH}")

    write_support_files()
    collect_license_files(args.python)
    if ffmpeg is not None:
        shutil.copy2(ffmpeg, APP_DIR / "ffmpeg.exe")
        collect_ffmpeg_license(ffmpeg)
        print(f"Bundled FFmpeg from {ffmpeg}")
    else:
        print("FFmpeg not bundled; recipients with FFmpeg on PATH can still combine clips.")

    if args.zip:
        shutil.make_archive(
            str(ZIP_PATH.with_suffix("")), "zip", root_dir=str(DIST_DIR), base_dir=APP_DIR.name
        )
        print(f"ZIP: {ZIP_PATH}")

    print(f"EXE: {EXE_PATH}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return build(args)
    except BuildError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
