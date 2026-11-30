# irHighlights

Windows desktop app for finding Events worth keeping in an iRacing replay tape and recording them with **iRacing's own in-game video recorder**.

## What it does

- Finds the Replay markers iRacing stored in the replay tape using supported broadcast commands.
- Stops when iRacing's incident search starts advancing five seconds at a time, which is what the search does once no Replay marker remains; those playback steps are not Replay markers.
- Optionally scans replay telemetry for clearly labelled **Candidates**: Spin, Off-track, Near-miss candidate and Player incident count. Each Candidate kind has its own Candidate threshold that decides whether telemetry produces a Candidate.
- Can add a synthetic **Race start** Event. It can use a manual race-start mark or an auto-detect heuristic, then hold a selected far/wide view until a manual or heuristic **First-corner handoff** and switch to **Incident auto-shot**.
- Lets you review, include/exclude, seek to, and configure each Event in a PySide6 GUI, and edit the driver names burned into each Native clip.
- Seeks by replay frame, applies Camera plans (including the Race start handoff and iRacing's Incident auto-shot camera), and starts/stops native capture through SDK broadcast commands.
- Optionally records a short B-roll pass and renders an **Overlay** — the Intro, lower-thirds and leaderboard — into a **Final video**. B-roll is only used by the overlay Intro, so the real-time B-roll pass is skipped in Native-only mode.
- Copies Native clips to the output folder, writes the **Run manifest** at `highlight_manifest.json`, and assembles a **Combined video** with FFmpeg when available. A Recording run succeeds only when every promised stage succeeds: when Overlays are promised but cannot render, the run is failed, no Final video is claimed, and the Combined video and Native clips are preserved. Without Overlays the run is the diagnostic Native-only mode: it produces Native clips and a Combined video but no Final video.
- Processes selected Events in replay order regardless of discovery order, and states that replay order in the status log at run start.
- Gives each Event its own Status in the review table — Pending, Recorded, Recorded (partial), No native file detected, Stopped, or Failed — independent of the Recording run outcome; the **Run manifest** still records `run_status` and stage status separately.

## Language

The domain terms come from [GLOSSARY.md](GLOSSARY.md); the decisions behind them are in [docs/adr/](docs/adr/).

- **Event**: A row in the review table, the only selection mechanism for a Recording run. An Event is a Replay marker, a Candidate, or a Race start.
- **Include**: The review choice on an Event that decides whether a Recording run captures it. Review filters and the Drivers to include drawer set its default value; you can change it on the Event row.
- **Replay marker**: an incident marker iRacing stored in the replay tape. "Official" means only that the marker is present in the tape, not that a steward classified it.
- **Candidate**: a telemetry-derived Event offered for review because it matches a heuristic. Its kind says why it was created — Spin, Off-track, Near-miss candidate (a small longitudinal gap), or Player incident count — and it may be a false positive. A **Candidate threshold** is the per-kind limit that decides whether telemetry produces a Candidate; each affects only its own kind. Spin, Off-track and Player incident count use minimum limits, while Near-miss candidate uses a maximum longitudinal gap.
- **Race start**: a synthetic Event that marks the race start for a wide opening clip. It is not an incident.
- **Native clip**: an untouched video file that iRacing's recorder produced for a selected Event.
- **Combined video**: one video assembled from Native clips.
- **Final video**: the overlaid output the app presents when a Recording run finishes. Without overlays there is no Final video; the Combined video remains available.
- **Overlay**: the presentation layer of a Final video — the Intro, lower-thirds and leaderboard.
- **Native-only mode**: a diagnostic mode that produces Native clips and a Combined video but no Final video. It also skips the real-time B-roll pass: no `broll_*.mp4` file is written and `highlight_manifest.json` records no `broll_clip`. The saved B-roll preference is kept for when Overlays are enabled again.

## Demo

Every Event is listed by default in the Event table, and the **Include** checkbox on each row decides what a Recording run captures. Excluded Events stay visible but dimmed; **Hide excluded** is an explicit opt-in view toggle that hides only excluded rows without changing **Include**. Turning it off restores them. "Optional telemetry Candidates" are optional to discover, not hidden from the table. The **Clear event table** button in **Controls** empties the review table and discards the current Events along with their **Include** states and driver-name edits; there is no confirmation dialog. It is disabled while an operation is active or when the table is empty. **Find replay markers** or **Find candidates** can be run again to repopulate the review table, and the same replay yields its Events again. Clearing leaves settings, session selection, manual race marks and the connection state untouched. Screenshots use illustrative replay data and can be regenerated with `docs/media/capture_screenshots.py`.

![irHighlights review window](docs/media/review-window.png)

Each Event shows the replay frame, time, driver, Event kind, Provenance, Severity, evidence, and its own Status, independent of the Recording run outcome. Provenance says where the Event came from; Severity appears only for Candidates — Replay markers and Race starts carry provenance alone.

![Event review table](docs/media/event-review.png)

Every pull request must include a screenshot or GIF in the **Demo** section of `.github/pull_request_template.md`: UI changes show the visible change, and other changes show the resulting output or artifact. Never capture a Qt GUI with `QT_QPA_PLATFORM=offscreen` — that plugin has no font database here and renders text as empty boxes. Use `python docs/media/capture_widget.py --out demo.png --title "Candidate thresholds"` (or `--object-name`/no selector for the whole window) and confirm readable text with `powershell -ExecutionPolicy Bypass -File docs/media/verify_screenshot_text.ps1 -Path demo.png -Expected "Player incident count increase"` before attaching it with `gh pr create --attach` or `gh pr edit <number> --attach`. Do not leave the placeholder image in the PR body.

## Important limitations

- `.rpy` is a proprietary replay format. iRacing's recorder is the only video source: the app **does not decode the replay file or synthesize footage**. iRacing must load the replay before the app can find or record Events.
- "Official" means only that a Replay marker is present in the replay tape, not that a steward classified it. The SDK does not expose a complete typed steward log for every car, so the app does not invent a contact/off-track classification for those markers.
- Candidates are not iRacing Incidents. They are optional review Events and may include false positives; the per-kind Candidate thresholds are heuristics, not classifications.
- Race start detection and first-corner heuristics are best-effort. Use **Mark race start** / **Mark first corner** when auto-detection picks the wrong point; manual marks override heuristics.
- Replay/camera broadcasts only work while you are out of the car. Camera switching during native capture depends on iRacing broadcast behavior; if the First-corner handoff fails, the Native clip is preserved and the failure is recorded in the Run manifest.
- The incident search moves forward through the tape, so a marker located exactly at frame 0 cannot be reported.
- Replay time-to-frame conversions assume 60 fps; tapes recorded at a different tick rate may need adjusted Pre-roll and Post-roll values.
- iRacing has no supported SDK command to open a `.rpy` by path. Load the replay in iRacing first, then use the recorder while iRacing stays open.
- The leaderboard is sampled only while a selected Event's Native clip is being captured. Lead changes outside those Native clip windows are not shown; this is not a full-race standings replay.
- Camera commands for the B-roll pass may be rejected by some iRacing builds/camera packages. The Recording run continues with the camera already selected in iRacing.

## Requirements

- Windows-only
- iRacing installed, signed in, and able to load the replay and its required content
- Native video capture enabled in iRacing's video settings, with its video folder matching the app's **Native video folder** setting
- Python 3.11+ (64-bit recommended)
- iRacing shared-memory telemetry enabled (normally enabled; check `irsdkEnableMem=1` in `Documents\iRacing\app.ini` if connection fails)
- Optional: [FFmpeg](https://ffmpeg.org/) on `PATH` to assemble a Combined video
- For a Final video: an FFmpeg build with the `ass` filter (`libass`). When Overlays are promised but cannot render — for example because FFmpeg or `libass` is missing — the run is failed, no Final video is claimed, and the Combined video and Native clips are preserved; the status log reports the failure.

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

`--python PATH` selects a different interpreter; it must have the app's requirements (PySide6, pyirsdk, PyYAML) installed too, not just PyInstaller. `--ffmpeg PATH` bundles a specific `ffmpeg.exe`, and by default the `ffmpeg` on `PATH` is bundled (Scoop shims are resolved to their real target). `--no-ffmpeg` only means nothing is bundled: a recipient who has FFmpeg on `PATH` still gets a Combined video, and otherwise the Native clips are preserved. `--zip` also creates `dist\irHighlights.zip`.

Hand out the whole `dist\irHighlights` folder (including its `_internal\` subfolder) and run `dist\irHighlights\irHighlights.exe`. Recipients do not need Python, PySide6, or FFmpeg installed, but they still need iRacing installed and running with the replay loaded, native video capture enabled, and shared-memory telemetry enabled. The folder includes `README.txt`, `THIRD_PARTY_NOTICES.md`, license texts in `licenses\`, and (when FFmpeg is bundled) `FFmpeg-SOURCE-OFFER.txt`.

The **Build Windows exe** GitHub Actions workflow has two jobs. `Run tests` runs `python -m unittest discover -s tests` on every PR to `main` and on every push to `main`; PRs must have this check green before they can merge, and `main` is PR-only. `Build Windows standalone app` waits for `Run tests` and builds the zip only on pushes to `main`, publishing it as an Actions artifact. The tests are hermetic: recorder tests patch their FFmpeg lookup instead of relying on a host install. CI builds use `--no-ffmpeg`, so install FFmpeg separately (or put `ffmpeg.exe` beside the exe) to assemble a Combined video. See [ADR 0005](docs/adr/0005-public-repo-required-checks.md) for why the repository is public and how the required check is enforced.

## Normal workflow

1. Launch iRacing, sign in, and load the replay you want to review. Stay out of the car / in replay-spectator mode.
2. The main window opens with a compact two-column settings grid whose first cell is **Controls**. In **Controls**, click **Check iRacing** to confirm the live SDK connection and replay state; discovery stays unavailable until it succeeds. The connection icon at the far right of the **irHighlights** title reflects the state and explains it in its tooltip and accessible name; no connection sentence is shown in Controls.
3. In **Controls**, click **Find replay markers** to collect iRacing's Replay markers.
4. Optionally click **Add race start event**. Use **Mark race start** / **Mark first corner** for manual overrides, or leave auto-detect enabled for a heuristic Race start / First-corner pass.
5. Review the Event table. Candidate scanning is opt-in: **Find replay markers** never produces Candidates, while the optional **Find candidates** scan in **Controls** is the only one that adds telemetry-derived Candidates. The compact **review toolbar** above the table shows the live included count and opens the **Event types drawer**, where the **Review filters — included Event types** checkboxes change **Include** on every existing Event of the matching type and on later matching Events, both when switched on and off. The drawer's options come from the same source list used by discovery and Candidate thresholds; there is no separate Event type list. The toolbar also opens the **Drivers to include** drawer: every driver iRacing reports for the loaded replay is listed before any scan and starts included unless a saved exclusion applies. An Event with drivers is included only when its Event type is enabled and at least one of those drivers is selected; a Race start has no driver and follows Event types alone. The drawer keeps a bounded, scrollable list with a search field, **All** / **None** buttons and an **N of M included** count. Editing an Event's **Drivers** cell does not change the filter. Changing a Review filter does not change what discovery produces or hide a row while **Hide excluded** is off: every Event is listed, excluded Events stay visible but dimmed, and the toolbar count shows how many Events are included. **Hide excluded** is a separate, opt-in view control: with it on, newly excluded rows are hidden and turning it off restores them, without rewriting **Include**; the count still covers every Event. You can still set any row's **Include** checkbox directly. The **Autoscroll to latest Event** checkbox is on by default and follows the most recently added or Status-updated Event; clear it to keep the current scroll position, and the choice is saved like the other settings. Scan scope still defaults to the current Session at discovery time. Candidates may still be false positives and remain for review. To start a fresh review, use **Clear event table** in **Controls** to empty the review table without a confirmation dialog; rerun **Find replay markers** or **Find candidates** to repopulate it.

The optional Candidate scan now scans the selected Session to the actual end of the Replay tape; Replay marker discovery is already scoped by Session selection. If the status log says the scan could not land on that Session (for example, because it is not present on the Replay tape), the session filter is used from the current replay position, so Sessions that were not selected are ignored.

6. Adjust Pre-roll, Post-roll, output folder, Native video folder, camera settings, and the **Candidate thresholds** group. The **Race start clip** section and the primary **Overlay** controls are open by default. Only **Candidate thresholds** and **Overlay** end in an inline **Advanced Options** strip: **Candidate thresholds** hides its limits there, while **Overlay** hides B-roll, fonts, cue time offset and fallback size/FPS. For a Race start, set the far camera group/index. Changes are saved immediately; there is no separate save action. Settings controls, including Candidate thresholds, are locked while a Recording run is active.
7. In **Overlay**, set the **Video title** (the detected track name is used when blank), Intro length and leaderboard rows from the primary controls; open its **Advanced Options** strip for B-roll camera/length, cue time offset, font family/folder and fallback size/FPS. Open the **Candidate thresholds** strip to set Player incident count (minimum increase, default 1), Off-track (minimum consecutive off-track samples, default 1), Spin (minimum yaw rate in rad/s, default 1.15), and Near-miss candidate (maximum lap-fraction gap, default 0.00035). Edit the **Drivers** cell of any Event to add comma-separated names for its lower-third.
8. Set each Event's **Include** checkbox for the Events you want, then use the **Controls** action grid: **Jump to selected event** opens the selected Event in iRacing, **Record selected native clips** starts the run, and **Stop safely** is available whenever an operation is active. It requests a safe stop for a scan, jump or Recording run and stays clickable until that operation finishes. Inclusion and driver-name edits stay attached to their Event by stable Event identity across rediscovery.

A full-width progress bar and a full-width status log sit beneath the review table, so both span the window alongside it. The status log stays between 90 and 150 pixels tall and remains the authoritative record of the run.

The recorder controls replay position, playback, camera selection, and native capture through iRacing's SDK. Avoid changing replay controls while a Recording run is active. **Stop safely** pauses replay playback and ends native capture before the Recording run completes its output. When the Recording run finishes, including after **Stop safely**, the recorder restores the replay position and camera it found at the start; playback resumes only if replay was playing before the run and the run was not stopped. A restoration failure is recorded in the status log.

The status log is the authoritative human-readable record of a Recording run: it notes excluded Events that were skipped, disabled B-roll, the B-roll pass and Overlay stage skipped in Native-only mode, failed stages, run-level errors prefixed `ERROR:`, and any failure to restore the replay position or camera.

Before each Native clip the recorder verifies that replay is actually paused, then retries a seek that does not settle, giving every retry a full seek window. A play head that never leaves its previous frame is treated as a dropped seek and retried; a seek still in progress is left to finish instead of being re-sent. If iRacing clamps a seek to a nearby frame after the requested one (for example, at a session boundary), recording continues from that frame and `highlight_manifest.json` records `seek_target_frame`, `seek_actual_frame`, and `seek_inexact`, with matching `camera_seek_*` fields for an inexact camera seek. If a selected Native clip's play head never settles after the retries, the error message names both the target frame and the last observed replay frame. B-roll uses the same pause/seek checks, but a B-roll capture failure is best-effort: it is logged as a status line without failing the Recording run, and the Intro stage still succeeds when it renders.

## Output

The app watches iRacing's configured video output folder (normally `%USERPROFILE%\OneDrive\Documents\iRacing\videos` when OneDrive Documents is active, otherwise `%USERPROFILE%\Documents\iRacing\videos`) for Native clips created by native capture. A saved setting that still points at the old non-OneDrive default is migrated automatically when the OneDrive folder exists; if a Native clip is only found in that fallback folder, the log tells you to update the setting.

Selected output directory contents (these are literal paths, not domain terms):

- `highlights.mp4` (or `highlights_1.mp4`, `highlights_2.mp4`, ... when that name already exists): the Final video — the overlaid output the app presents when a Recording run finishes. It is written only after every promised Overlay stage succeeds. A successful retry never overwrites an existing Final video. A failed Overlay presentation stage means no Final video is written and the run is failed; the Combined video and Native clips are preserved. In Native-only mode no Final video is produced.
- `highlights_YYYYMMDD_HHMMSS.mp4` (or iRacing's native extension for a single-Event Recording run): the Combined video — one video assembled from Native clips from the run. After a successful Overlay render it is retained/renamed with a `_raw` suffix (for example `highlights_YYYYMMDD_HHMMSS_raw.mp4`). If rendering fails it stays at its original path, which is still the path recorded in the Run manifest. Native-only mode still produces a Combined video but no Final video.
- `highlight_manifest.json` (or `highlight_manifest_1.json`, ... for later attempts): the Run manifest — schema version 4. Each retry attempt produces its own Run manifest. Besides Event frames, settings, Native clip paths, Video title and detected track name, render plan, and per-stage Overlay status, it records `output_mode` (`overlays` or `native_only`), `run_status` (`success`, `failed` or `stopped`), `stages` (`native_clips`, `combined_video`, `presentation`), `combined_output` (the Combined video path) and `final_output` (the overlaid Final video path only). Older Run manifests stay readable with defaults and no invented Final video claim; they keep their existing event ids and load with defaults for provenance and replay tape.
- `preroll.mp4`: the rendered Intro (a historical filename): B-roll footage when captured, otherwise a plain text title sequence.
- `*.ass`: UTF-8 subtitle cue files used for the Intro and each overlaid Native clip.
- `clip_###_*`: Native clip copies for each captured Event. Native clips are retained in every mode — both in Native-only mode and after a successful Combined video is created — and a failed Overlay presentation stage never deletes them. If a promised Overlay stage fails, no Final video is claimed and the run is failed while the Combined video and Native clips are preserved.

When an Overlays-mode run succeeds, the Final video opens automatically. Native-only mode has no Final video, so the status log reports the Combined video path and nothing is opened automatically.

## Camera behavior

By default, **Use iRacing Incident auto-shot** (saved under `auto_camera`) enables iRacing's automatic shot selection (Incident auto-shot); clearing it only turns that bit off. A Recording run always focuses the camera on the Event's driver car — the same target **Jump to selected event** uses — with the configured Incident camera group and Cam #, whether or not that checkbox is selected. If the car number cannot be resolved, the status log names the car index and the configured incident camera is applied while the replay head is still at the Event; a rejected camera group or index is logged without failing the clip. Native clips start 4 seconds before and end 2 seconds after each Event, and the incident camera group resolves to iRacing's **Chase** group by name (camera index 0) when that group is available. Selecting a named group saves the name and re-resolves it in later sessions; the numeric group is a fallback when that name is unavailable. Camera group and camera index are exposed as fallback configuration because camera availability depends on the track/car/replay. Each Race start carries its own Camera plan: a fixed far view until its First-corner handoff, then Incident auto-shot; this plan is unchanged by the checkbox. The optional B-roll pass saves and restores the camera that was selected before it ran. The camera found before a Recording run is restored when it finishes, including after **Stop safely**; a restoration failure is recorded in the status log.

## Overlay behavior

Overlays are enabled by default in saved settings. An Overlay is the presentation layer of a Final video: the Intro, lower-thirds and leaderboard. The Intro uses the Video title over the detected track name (detected during **Check iRacing**); each Native clip gets a lower-third from its Event kind and editable **Drivers** cell, plus a top-N leaderboard that refreshes on confirmed lead changes inside that Native clip. **B-roll time offset** shifts the Intro's title/track cues within the Intro; **Cue time offset** shifts the lower-third and leaderboard cues within each Native clip. Both are clamped to the rendered duration. Font family is passed to ASS `Fontname`; an optional fonts folder is passed to FFmpeg via `-fontsdir`. `overlay_width`, `overlay_height` and `overlay_fps` are kept in settings as fallbacks only when neither `ffprobe` nor FFmpeg can read the clip geometry.

The B-roll Intro is recorded in real time with iRacing's own recorder, so its configured length (plus file-flush time) is added to the run before Event capture — but only in Overlays mode: Native-only mode skips the B-roll pass entirely. B-roll capture is best-effort: a failed B-roll pass is logged as a status line without failing the run, and the Intro stage still succeeds when it renders. Native clips are also re-encoded to burn in the Overlay, so a long selection takes noticeably longer than a Native-only run. Recording/B-roll can be stopped with **Stop safely**; the Final-video rendering step deliberately finishes (bounded by FFmpeg timeouts) so an existing output is never left half-written. A successful Overlays-mode run opens the Final video automatically; Native-only mode has no Final video to open and reports the Combined video path in the status log instead.

Under the strict output contract, an Overlay is part of the promised output. If FFmpeg or `libass` is missing, the concat fails, the Intro fails while Intro is enabled, or a clip encode fails, no Final video is written and the run is failed. The Combined video and the relevant Native clips are preserved, and the status log reports the failure; there is no path that claims a Final video after a failed Overlay presentation stage.

## Settings and safety

Settings are saved under `%APPDATA%\irHighlights\settings.json`, not in the application install directory, using the existing atomic JSON settings store. Every change is persisted immediately as you make it, with no separate save action or button; an older settings file is merged key-by-key with defaults when it loads. The output folder and the **Candidate thresholds** group are among these saved settings, so the output folder is not requested again on each Recording run. Settings files from earlier versions load with defaults for any newly introduced fields, including the Candidate thresholds.

Driver filters add four values to that store: `excluded_drivers`, `hide_excluded`, `event_types_expanded` and `drivers_expanded`. Only exclusions are saved, keyed by the car index and the driver name iRacing reported for it; a reused car index with a different reported name does not inherit the old exclusion. Absent or invalid values take the defaults of no exclusions, Hide excluded off, and both drawers collapsed, so older settings files open with the compact layout and every Event listed.

While a Recording run is active, the settings controls — including Candidate thresholds — are disabled and become available again when the run ends, so a run cannot be changed mid-flight. The inline **Advanced Options** strips and the review toolbar's **Event types** and **Drivers** drawers are persisted view state rather than run settings: an older settings file opens with all four collapsed, and each control remembers whether its panel is shown when the window is reopened. Those controls stay enabled during a Recording run, and their changes are saved immediately even while the ordinary settings are locked.

This tool sends only supported broadcast commands to iRacing through its supported broadcast interface. iRacing's recorder is the only video source: the app does not decode the replay file or synthesize footage, and it does not use keyboard automation for replay playback or video capture. Still, native capture can consume significant disk, CPU, and GPU resources; test a short replay first.
