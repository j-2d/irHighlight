# irHighlights

Windows desktop app for finding incident moments in an iRacing replay and recording selected highlights with **iRacing's own in-game video recorder**.

## What it does

- Finds the replay's built-in iRacing incident markers using the supported replay SDK commands.
- Stops honestly when iRacing's incident search starts advancing five seconds at a time, which is what the search does once no marker remains; those playback steps are not recorded as incidents.
- Optionally scans replay telemetry for clearly labelled **candidate** spins, off-tracks, acceleration spikes, and close passes.
- Can add a synthetic **Race start** event. It can use a manual race-start mark or an auto-detect heuristic, then hold a selected far/wide camera until a manual/heuristic first-corner handoff and switch to incident auto-shot.
- Lets you review, include/exclude, seek to, and configure each event in a PySide6 GUI, and edit the driver names burned into each clip.
- Seeks by replay frame, applies camera plans (including the race-start handoff and iRacing's incident auto-shot camera), and starts/stops native video capture through SDK broadcast commands.
- Optionally records a short B-roll pass and renders an animated intro plus per-clip lower-thirds and leaderboard.
- Copies native clips to the selected output folder, writes `highlight_manifest.json`, and combines clips with FFmpeg when available.

## Demo

The event table lists official replay markers and optional telemetry candidates; select the rows to record. Screenshots use illustrative replay data and can be regenerated with `docs/media/capture_screenshots.py`.

![irHighlights review window](docs/media/review-window.png)

Each row shows the replay frame, time, driver, event type, severity, evidence, and recording status.

![Event review table](docs/media/event-review.png)

Pull requests use the same kind of visual proof: see `.github/pull_request_template.md` for the **Demo** section and `gh pr create --attach` for adding a screenshot.

## Important limitations

- `.rpy` is a proprietary replay format. The app **does not decode it directly**. iRacing must load the replay before the app can find or record events.
- “Official” means an incident marker present in the replay tape. The SDK does not expose a complete typed steward log for every car, so the app does not invent a contact/off-track classification for those markers.
- Telemetry hints are not confirmed incidents. They are optional review candidates and may include false positives.
- Race start detection and first-corner heuristics are best-effort. Use **Mark race start** / **Mark first corner** when auto-detection picks the wrong point; manual marks override heuristics.
- Replay/camera broadcasts only work while you are out of the car. Camera switching during native capture depends on iRacing broadcast behavior; if handoff fails, the clip is preserved and the failure is recorded in the manifest.
- The incident search moves forward through the tape, so a marker located exactly at frame 0 cannot be reported.
- Replay time-to-frame conversions assume 60 fps; tapes recorded at a different tick rate may need adjusted pre-roll/post-roll values.
- iRacing has no supported SDK command to open a `.rpy` by path. Load the replay in iRacing first, then use the recorder while iRacing stays open.
- The leaderboard is sampled only while a selected highlight is being captured. Lead changes outside those clip windows are not shown; this is not a full-race standings replay.
- Camera commands for the B-roll pass may be rejected by some iRacing builds/camera packages. The run continues with the camera already selected in iRacing.

## Requirements

- Windows
- iRacing installed, signed in, and able to load the replay and its required content
- Native video capture enabled in iRacing's video settings, with its video folder matching the app's **Native video folder** setting
- Python 3.11+ (64-bit recommended)
- iRacing shared-memory telemetry enabled (normally enabled; check `irsdkEnableMem=1` in `Documents\iRacing\app.ini` if connection fails)
- Optional: [FFmpeg](https://ffmpeg.org/) on `PATH` to create one combined video
- For rendered overlays: an FFmpeg build with the `ass` filter (`libass`); without it, clips are kept native and the log explains why overlays were skipped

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

`--python PATH` selects a different interpreter; it must have the app's requirements (PySide6, pyirsdk, PyYAML) installed too, not just PyInstaller. `--ffmpeg PATH` bundles a specific `ffmpeg.exe`, and by default the `ffmpeg` on `PATH` is bundled (Scoop shims are resolved to their real target). `--no-ffmpeg` only means nothing is bundled: a recipient who has FFmpeg on `PATH` still gets combined clips, and otherwise the native clips are preserved. `--zip` also creates `dist\irHighlights.zip`.

Hand out the whole `dist\irHighlights` folder (including its `_internal\` subfolder) and run `dist\irHighlights\irHighlights.exe`. Recipients do not need Python, PySide6, or FFmpeg installed, but they still need iRacing installed and running with the replay loaded, native video capture enabled, and shared-memory telemetry enabled. The folder includes `README.txt`, `THIRD_PARTY_NOTICES.md`, license texts in `licenses\`, and (when FFmpeg is bundled) `FFmpeg-SOURCE-OFFER.txt`.

The **Build Windows exe** GitHub Actions workflow runs the tests and builds the zip only when a new commit is pushed to `main`, publishing it as an Actions artifact. CI builds use `--no-ffmpeg`, so install FFmpeg separately (or put `ffmpeg.exe` beside the exe) to combine clips.

## Normal workflow

1. Launch iRacing, sign in, and load the replay you want to review. Stay out of the car / in replay-spectator mode.
2. Open the app and click **Check iRacing** to confirm the live SDK connection and replay state.
3. Click **Find official incidents** to collect iRacing's replay incident markers.
4. Optionally click **Add race start event**. Use **Mark race start** / **Mark first corner** for manual overrides, or leave auto-detect enabled for a heuristic race-start/first-corner pass.
5. Review the event table. Optionally click **Find optional telemetry hints** for more candidates.
6. Adjust pre-roll, post-roll, output folder, native video folder, and camera settings. For race-start clips, set the far camera group/index. Changes are saved immediately; there is no separate save step.
7. In **Overlay**, set the event name (the detected track name is used when blank), intro length, B-roll camera/length, leaderboard rows, and font family/folder. Edit the **Drivers** cell of any event to add comma-separated names for its lower-third.
8. Select desired events and click **Record selected native highlights**.

The recorder controls replay position, playback, camera selection, and native capture through iRacing's SDK. Avoid changing replay controls while a recording run is active. **Stop safely** pauses playback and ends any active native capture before returning control.

Before each clip the recorder verifies that replay is actually paused, then retries a seek that does not settle, giving every retry a full seek window. A play head that never leaves its previous frame is treated as a dropped seek and retried; a seek still in progress is left to finish instead of being re-sent. If iRacing clamps a seek to a nearby frame after the requested one (for example, at a session boundary), recording continues from that frame and `highlight_manifest.json` records `seek_target_frame`, `seek_actual_frame`, and `seek_inexact`, with matching `camera_seek_*` fields for an inexact camera seek. If a selected clip's play head never settles after the retries, the error message names both the target frame and the last observed replay frame. B-roll uses the same pause/seek checks, but a B-roll failure is logged as a status line and the run continues without intro footage.

## Output

The app watches iRacing's configured video output folder (normally `%USERPROFILE%\OneDrive\Documents\iRacing\videos` when OneDrive Documents is active, otherwise `%USERPROFILE%\Documents\iRacing\videos`) for files created by native capture. A saved setting that still points at the old non-OneDrive default is migrated automatically when the OneDrive folder exists; if a clip is only found in that fallback folder, the log tells you to update the setting.

Selected output directory contents:

- `highlights.mp4`: the final output the app opens when recording finishes or is stopped safely. When overlays render, this is the overlaid video; without overlays the combined highlight keeps its timestamped name instead.
- `highlights_YYYYMMDD_HHMMSS.mp4` (or iRacing's native extension for single-clip runs): the untouched combined native video produced during the run. After a successful overlay render it is renamed `<stem>_raw<suffix>` (for example `highlights_YYYYMMDD_HHMMSS_raw.mp4`). If rendering fails it stays at its original path, which is still the path recorded in the manifest.
- `highlights_raw.mp4`: a copy of a *pre-existing* `highlights.mp4` from an earlier run, made before a new overlaid output replaces it. It is not the raw combine from the current run.
- `highlight_manifest.json`: schema version, event frames, settings, clip paths, recording status, detected track/event name, render plan, and per-stage overlay status. Older manifests remain readable.
- `preroll.mp4`: the rendered intro (B-roll footage when captured, otherwise a plain title card).
- `*.ass`: UTF-8 subtitle cue files used for the intro and each overlaid clip.
- `clip_###_*`: native copies of each captured incident. With overlays enabled these are intentionally retained so an overlay failure can never drop an incident from the final video. With overlays disabled they are deleted only after a successful combined highlight is created; if FFmpeg is unavailable, `ass`/`libass` is missing, or clips cannot be concatenated, the native clips (and any combined video that was successfully created) are preserved.

## Camera behavior

By default, the recorder enables iRacing's automatic shot selection and asks iRacing to focus the replay incident camera. Clips start 4 seconds before and end 2 seconds after each event, and the incident camera group resolves to iRacing's **Chase** group by name (camera index 0) when that group is available. Selecting a named group saves the name and re-resolves it in later sessions; the numeric group is a fallback when that name is unavailable. Camera group and camera index are exposed as a fallback configuration because camera availability depends on the track/car/replay. Race-start events carry their own far camera and first-corner handoff plan, and the optional B-roll pass saves and restores the camera that was selected before it ran.

## Overlay behavior

Overlays are enabled by default in saved settings. The intro uses the event name over the detected track name (detected during **Check iRacing**); each clip gets a lower-third from its kind and editable **Drivers** cell, plus a top-N leaderboard that refreshes on confirmed lead changes inside that clip. **B-roll time offset** shifts the intro event/track cues within the intro; **Cue time offset** shifts the lower-third and leaderboard cues within each native clip. Both are clamped to the rendered duration. Font family is passed to ASS `Fontname`; an optional fonts folder is passed to FFmpeg via `-fontsdir`. `overlay_width`, `overlay_height` and `overlay_fps` are kept in settings as fallbacks only when neither `ffprobe` nor FFmpeg can read the clip geometry.

The B-roll intro is recorded in real time with iRacing's own recorder, so its configured length (plus file-flush time) is added to the run before incident capture. Native clips are also re-encoded to burn in overlays, so a long selection takes noticeably longer than a native-only run. Recording/B-roll can be cancelled with **Stop safely**; the final rendering step deliberately finishes (bounded by FFmpeg timeouts) so an existing output is never left half-written.

## Settings and safety

Settings are saved under `%APPDATA%\irHighlights\settings.json`, not in the application install directory. Every change is persisted immediately as you make it, with no separate save step or button. The output folder is one of these saved settings, so it is not requested again on each Recording run. Settings files from earlier versions load with defaults for any newly introduced fields.

While a Recording run is active, the settings controls are disabled and become available again when the run ends, so a run cannot be changed mid-flight.

This tool sends commands only to iRacing through its supported broadcast interface. It does not use keyboard automation for replay playback or video capture. Still, native capture can consume significant disk, CPU, and GPU resources; test a short replay first.
