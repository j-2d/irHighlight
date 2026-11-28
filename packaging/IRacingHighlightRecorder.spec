# -*- mode: python ; coding: utf-8 -*-
"""One-folder, windowed Windows build for iRacing Highlight Recorder."""

from pathlib import Path

# SPECPATH is supplied by PyInstaller and may be relative; make the source
# location independent of the caller's working directory.
spec_location = Path(SPECPATH).resolve()
spec_dir = spec_location if spec_location.is_dir() else spec_location.parent
project_root = spec_dir.parent

# QtCore, QtGui and QtWidgets are required and are deliberately not excluded.
excluded_qt_modules = [
    "PySide6.QtWebEngine",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebChannel",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DQuick",
    "PySide6.Qt3DQuickInput",
    "PySide6.Qt3DRender",
    "PySide6.QtQuick3D",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2",
    "PySide6.QtQml",
    "PySide6.QtQmlTooling",
]

windowed = True

a = Analysis(
    [str(project_root / "main.py")],
    pathex=[str(project_root)],
    binaries=[],
    datas=[],
    hiddenimports=["irsdk"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excluded_qt_modules,
    noarchive=False,
)

# PySide6's hook collects Qt binaries independently of Analysis.excludes, so
# Qt PDF DLLs and the qpdf image plugin survive the module exclusion. Drop only
# those binaries by basename; Qt6Core/Gui/Widgets and qwindows stay untouched.
pdf_binary_names = {"qt6pdf.dll", "qt6pdfwidgets.dll", "qpdf.dll"}
a.binaries = [
    entry for entry in a.binaries
    if Path(entry[0]).name.lower() not in pdf_binary_names
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="IRacingHighlightRecorder",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=not windowed,  # PyInstaller's windowed mode on Windows
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="IRacingHighlightRecorder",
)
