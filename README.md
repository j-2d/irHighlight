# iRacing Highlight Recorder

Windows desktop app for finding incident moments in an iRacing replay and recording selected highlights with **iRacing's own in-game video recorder**.

## What it does

- Finds the replay's built-in iRacing incident markers using the supported replay SDK commands.
- Stops honestly when iRacing's incident search starts advancing five seconds at a time, which is what the search does once no marker remains; those playback steps are not recorded as incidents.
- Optionally scans replay telemetry for clearly labelled **candidate** spins, off-tracks, acceleration spikes, and close passes.
- Can add a synthetic **Race start** event. It can use a manual race-start mark or an auto-detect heuristic, then hold a selected far/wide camera until a manual/heuristic first-corner handoff and switch to incident auto-shot.
- Lets you review, include/exclude, seek to, and configure each event in a PySide6 GUI.
- Seeks by replay frame, applies camera plans, and starts/stops native video capture through SDK broadcast commands.
- Copies native clips to the selected output folder, writes `highlight_manifest.json`, and combines clips with FFmpeg when available.

## Important limitations

- `.rpy` is a proprietary replay format. The app **does not decode it directly**. iRacing must load the replay before the app can find or record events.
- “Official” means an incident marker present in the replay tape. The SDK does not expose a complete typed steward log for every car, so the app does not invent a contact/off-track classification for those markers.
- Telemetry hints are not confirmed incidents. They are optional review candidates and may include false positives.
- Race start detection and first-corner heuristics are best-effort. Use **Mark race start** / **Mark first corner** when auto-detection picks the wrong point; manual marks override heuristics.
- Replay/camera broadcasts only work while you are out of the car. Camera switching during native capture depends on iRacing broadcast behavior; if handoff fails, the clip is preserved and the failure is recorded in the manifest.
- The incident search moves forward through the tape, so a marker located exactly at frame 0 cannot be reported.
- Replay time-to-frame conversions assume 60 fps; tapes recorded at a different tick rate may need adjusted pre-roll/post-roll values.
- iRacing has no supported SDK command to open a `.rpy` by path. Load the replay in iRacing first, then use the recorder while iRacing stays open.

## Requirements

- Windows
- iRacing installed, signed in, and able to load the replay and its required content
- Native video capture enabled in iRacing's video settings, with its video folder matching the app's **Native video folder** setting
- Python 3.11+ (64-bit recommended)
- iRacing shared-memory telemetry enabled (normally enabled; check `irsdkEnableMem=1` in `Documents\iRacing\app.ini` if connection fails)
- Optional: [FFmpeg](https://ffmpeg.org/) on `PATH` to create one combined video

## Install

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python main.py
```

## Standalone Windows build

From the activated virtual environment (the same interpreter used to run the app):

```powershell
python -m pip install pyinstaller==6.22.3
python packaging/build_exe.py
```

`--python PATH` selects a different interpreter; it must have the app's requirements (PySide6, pyirsdk, PyYAML) installed too, not just PyInstaller. `--ffmpeg PATH` bundles a specific `ffmpeg.exe`, and by default the `ffmpeg` on `PATH` is bundled (Scoop shims are resolved to their real target). `--no-ffmpeg` only means nothing is bundled: a recipient who has FFmpeg on `PATH` still gets combined clips, and otherwise the native clips are preserved. `--zip` also creates `dist\IRacingHighlightRecorder.zip`.

Hand out the whole `dist\IRacingHighlightRecorder` folder (including its `_internal\` subfolder) and run `dist\IRacingHighlightRecorder\IRacingHighlightRecorder.exe`. Recipients do not need Python, PySide6, or FFmpeg installed, but they still need iRacing installed and running with the replay loaded, native video capture enabled, and shared-memory telemetry enabled. The folder includes `README.txt`, `THIRD_PARTY_NOTICES.md`, license texts in `licenses\`, and (when FFmpeg is bundled) `FFmpeg-SOURCE-OFFER.txt`.

The **Build Windows exe** GitHub Actions workflow runs the tests and builds the zip on pushes, pull requests, and tags. Tagged `v*` builds attach the zip to the GitHub release; CI builds use `--no-ffmpeg`, so install FFmpeg separately (or put `ffmpeg.exe` beside the exe) to combine clips.

## Normal workflow

1. Launch iRacing, sign in, and load the replay you want to review. Stay out of the car / in replay-spectator mode.
2. Open the app and click **Check iRacing** to confirm the live SDK connection and replay state.
3. Click **Find official incidents** to collect iRacing's replay incident markers.
4. Optionally click **Add race start event**. Use **Mark race start** / **Mark first corner** for manual overrides, or leave auto-detect enabled for a heuristic race-start/first-corner pass.
5. Review the event table. Optionally click **Find optional telemetry hints** for more candidates.
6. Adjust pre-roll, post-roll, output folder, native video folder, and camera settings. For race-start clips, set the far camera group/index.
7. Select desired events and click **Record selected native highlights**.

The recorder controls replay position, playback, camera selection, and native capture through iRacing's SDK. Avoid changing replay controls while a recording run is active. **Stop safely** pauses playback and ends any active native capture before returning control.

## Output

The app watches iRacing's configured video output folder (normally `%USERPROFILE%\OneDrive\Documents\iRacing\videos` when OneDrive Documents is active, otherwise `%USERPROFILE%\Documents\iRacing\videos`) for files created by native capture. A saved setting that still points at the old non-OneDrive default is migrated automatically when the OneDrive folder exists; if a clip is only found in that fallback folder, the log tells you to update the setting.

Selected output directory contents:

- `highlights_YYYYMMDD_HHMMSS.mp4` (or iRacing's native extension for single-clip runs): combined highlight output when combination/copy succeeds. The app opens this automatically when recording finishes or is stopped safely.
- `highlight_manifest.json`: event frames, settings, clip paths, and recording status.
- Intermediate `clip_###_*` files are deleted after a successful combined highlight is created. If FFmpeg is unavailable or clips cannot be concatenated, the native clips are preserved.

## Camera behavior

By default, the recorder enables iRacing's automatic shot selection and asks iRacing to focus the replay incident camera. Camera group and camera index are exposed as a fallback configuration because camera availability depends on the track/car/replay.

## Settings and safety

Settings are saved under `%APPDATA%\iRacing Highlight Recorder\settings.json`, not in the application install directory.

This tool sends commands only to iRacing through its supported broadcast interface. It does not use keyboard automation for replay playback or video capture. Still, native capture can consume significant disk, CPU, and GPU resources; test a short replay first.
