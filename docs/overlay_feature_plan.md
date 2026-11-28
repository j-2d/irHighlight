# Overlay feature plan

Goal: add a rendered title/preroll, a leaderboard that follows lead changes, and driver-name labels for the incident currently on screen, without losing the app's existing ability to fall back to plain native clips when FFmpeg or iRacing cooperation fails.

## Decisions already made

| Area | Decision |
| --- | --- |
| Preroll visuals | Record a dedicated B-roll pass with iRacing's own video recorder, using a configurable replay camera; animate titles over it. |
| Leaderboard | Sample `CarIdxPosition` during each native highlight capture (playback is 1× there), detect lead changes, burn in timed standings. |
| Driver labels | Make driver names editable per event in the review table; seed them from SDK/telemetry data where possible. |

Naming: the existing `pre_roll` setting (`settings.py:85`, `recorder.py:127`) means "seconds of replay before an incident". The new title sequence is called **intro/preroll** in code (`intro_seconds`, `preroll.mp4`) and **"Intro"** in the UI to avoid conflating the two.

## Target output

`highlights.mp4`:

1. Intro (default ~5 s): B-roll footage under "EVENT NAME" (custom) and "TRACK NAME" (auto-detected).
2. Each selected incident clip in review order, with:
   - a short lower-third naming the incident kind and the involved driver(s);
   - a top-N leaderboard box that appears at clip start and refreshes/highlights on each lead change inside that clip.

Failure mode stays honest: if FFmpeg, libass, or a camera command is unavailable, keep the untouched native clips plus `highlight_manifest.json` and log the reason.

---

## Phase 1 — Metadata, settings, and data model

Files: `app/core/sdk_client.py`, `app/core/models.py`, `app/core/settings.py`, `app/gui/main_window.py`.

**SDK metadata**

- Add `IRacingGateway.track_info()` next to `session_types()` (`sdk_client.py:159`). Read `WeekendInfo` through the existing `value()`/`__getitem__` session-YAML path, accepting both dict and attribute-shaped entries, and return `{"track_name", "track_display_name", "track_config_name"}`. Prefer `TrackDisplayName` plus `TrackConfigName`, falling back to `TrackName`, then to `""`. Use the same defensive parsing style as `session_types()` so missing YAML never blocks a run.
- Reuse `driver_names()` (`sdk_client.py:204-260`) for the leaderboard rows and driver seeding.
- Add gateway helpers for camera work (Phase 2):
  - `set_leader_camera(group, camera)` using `cam_switch_pos` with `csMode = -2` (leader), mirroring `set_incident_camera()` (`sdk_client.py:345`);
  - `set_auto_shot(enabled)` using `cam_set_state`; read the telemetry variable **`CamCameraState`** (not the `CameraState` enum class used at `sdk_client.py:291-294`), compute `state | 0x0010` or `state & ~0x0010`, and pass the masked result. Reading `CameraState` would fall through to session YAML and clear every other camera flag.
  - `set_camera_state(state)` for restoring the full captured state, and `set_car_camera(car_idx, group, camera)` using `cam_switch_num` if car-index restoration is needed.
  All helpers must fail with `IRacingConnectionError` in the same style as the existing commands.

**Models** (`models.py`)

- Extend `Incident` with `driver_names: list[str]` (default empty), `overlay_title: str` (default empty, manual override), `lead_changes: list[LeadChange]`, and `car_idx_b: int | None` (second car for a near-miss hint; `detector.py:96-100` currently names two cars in text but stores only `car_idx=a`). Keep `driver_name` for compatibility with saved manifests and existing tests.
- Add small dataclasses:
  - `StandingRow(car_idx, position, driver_name, gap_seconds)`;
  - `StandingSnapshot(frame, replay_time, rows)`;
  - `LeadChange(frame, replay_time, new_leader_idx, previous_leader_idx, snapshot)`;
  - `ClipOverlay(clip_path, start_frame, end_frame, intro_seconds, driver_names, lead_changes, standing_snapshots)`, used by the renderer and serialized in the manifest.
- Add `RenderPlan(track_name, event_name, intro_path, clips, ffmpeg_version, created_at)`.

**Settings** (`settings.py:81-140`)

Add flat, backwards-compatible fields (old settings files simply use defaults):

- `event_name: str = ""` — saved default for the custom event title; blank falls back to the detected track name.
- `overlay_enabled: bool = True`, `intro_seconds: float = 5.0`, `broll_enabled: bool = True`.
- `broll_camera_group: int = 1`, `broll_camera_index: int = 0`, `broll_start_frame: int = 0`, `broll_seconds: float = 5.0`, `broll_time_offset: float = 0.0`.
- `leaderboard_enabled: bool = True`, `leaderboard_rows: int = 5`.
- `overlay_font_family: str = "Arial"`, `overlay_fonts_dir: str = ""` (empty means `%WINDIR%\Fonts`), `overlay_time_offset: float = 0.0`. ASS `Fontname` takes a family name; the directory is passed separately via `-fontsdir`.
- `overlay_width: int = 0`, `overlay_height: int = 0`, `overlay_fps: int = 0` — fallback geometry only when `ffprobe` and `ffmpeg -i` parsing both fail.

Add each field to the `known` dict in `AppSettings.from_dict()` using the existing `text()`/`number()`/`boolean()` helpers, with sane bounds (intro 0–30 s, B-roll 1–30 s, rows 3–12).

To support the preflight display in Phase 2 without a big GUI rewrite, add the event-name `QLineEdit` to the existing settings grid in Phase 1; the rest of the overlay controls land in Phase 5.

---

## Phase 2 — B-roll capture pass

Files: `app/core/recorder.py`, `app/gui/main_window.py`.

- Add `_record_broll(gateway, watchers)` to `NativeRecorder` (`recorder.py:100-380`). It follows `_record_one()`'s proven sequence: pause → seek → settle → snapshot watchers → `start_video_capture()` → verify `vidcap_active()` → `play()` → wait until `broll_start_frame + broll_seconds * 60` → pause/end capture → `wait_for_new_file()` → copy to `broll_<n>.<ext>` in the output dir.
- Before capture, snapshot `CamCameraState`, `CamGroupNumber`, `CamCameraNumber`, and `CamCarIdx`; call `set_auto_shot(False)`, then `set_leader_camera(group, index)`. In a `finally` block, restore `CamCameraState` with `set_camera_state()` and reselect the saved car/group/camera via `cam_switch_pos`/`cam_switch_num` (or let the first incident clip's existing `_apply_camera()` restore the incident camera). If a broadcast is rejected, log a warning and still record using whatever camera the user has selected in iRacing — do not abort the highlight run.
- Run this pass once in `run()` (`recorder.py:501`) immediately after `gateway.connect()`/preflight and before the incident loop. On failure, set `self.broll_path = None`, log, and continue; the renderer then uses a plain animated title card.
- Capture is real time, so the pass adds `broll_seconds` (+ file flush time) of wall-clock time; show that in the GUI label and status line.
- `PreflightWorker` (`sdk_client.py:398-474`) adds `track_name` to its report; `_preflight_checked()` (`main_window.py:324-352`) displays "Detected: <track>" next to the event-name field added in Phase 1.

---

## Phase 3 — Leaderboard and lead-change sampling

Files: `app/core/standings.py` (new), `app/core/sdk_client.py`, `app/core/recorder.py`, `app/core/models.py`.

- Add `StandingsSampler` in a new `app/core/standings.py`:
  - `sample(gateway, driver_names) -> StandingSnapshot` reads `CarIdxPosition`, `CarIdxLapDistPct`, `CarIdxLap`, `CarIdxLapCompleted` and `ReplayFrameNum` via `gateway.value()`, skipping car indices with position 0 or unknown names.
  - `feed(snapshot)` compares the leader across samples and emits `LeadChange` only when the leader identity actually changes. **Apply a two-sample confirmation to any identity change**, not just zero/missing readings: replay positions can flip for one tick at a start/finish crossing when `CarIdxLapCompleted` advances before `CarIdxLapDistPct` wraps. As a stronger alternative, derive order from line-corrected `CarIdxLap`/`CarIdxLapDistPct` and use raw `CarIdxPosition` as a cross-check.
- Integrate sampling into the existing 50 ms polling loop in `_wait_for_end_frame()` (`recorder.py:191-218`) instead of starting a second polling thread: pass an optional sampler, call it only while replay is playing, and store samples with `frame - start_frame` offsets on the incident. This keeps sampling aligned with the exact capture window and avoids extra SDK connections.
- On each clip, capture the first valid standings snapshot even if no lead change occurs; that becomes the leaderboard's initial state. Record `capture_started_at`, the frame at which playback actually began, and `overlay_time_offset` in the render plan so cue times can be corrected if the native clip has a leading pause.
- Known limitation to document: standings only exist inside recorded clip windows, not for the whole race. Lead changes outside the selected clips are intentionally not shown.

---

## Phase 4 — Overlay rendering

Files: `app/core/overlay_renderer.py` (new), `app/core/recorder.py`, `app/core/settings.py`.

Use FFmpeg only (already invoked at `recorder.py:398-497`); no new Python media dependency. Prefer ASS subtitles over long `drawtext` chains: timed cues, styling, Unicode and font fallback are simpler, and text is written to a UTF-8 file instead of being embedded in a command line.

1. **Preflight**: check `ffmpeg` via `shutil.which()` and `ffmpeg -filters` for `ass`; check native clip resolution/rate with `ffprobe`, then by parsing `ffmpeg -i` stderr (already captured by `_run_ffmpeg()`), then `overlay_width`/`overlay_height`/`overlay_fps`. Missing pieces produce a warning and skip overlays, never delete raw clips.
2. **Intro clip** (`render_intro()`): when B-roll exists, take its first `intro_seconds` (trim + `fps`, `scale`, `pad` to the clip geometry); otherwise generate a dark background with `lavfi color`. Burn in the event name and detected track name as ASS cues (event name large, track name smaller), then encode to H.264/AAC → `preroll.mp4`.
3. **Per-clip overlays** (`render_clip()`): write one `.ass` file per clip containing:
   - an incident lower-third from `incident.kind`, `overlay_title` (if set), and `driver_names` (joined; blank names omitted, never "Unknown" if the user cleared them);
   - a leaderboard box from the initial `StandingSnapshot`, updated at each `LeadChange` time (`(change.frame - clip_start_frame)/60 + overlay_time_offset`), with the new leader highlighted for ~2 s.
   Apply with `-vf "ass=<escaped path>"` and `-fontsdir` when a custom font directory is set. Re-encode to a uniform `libx264`/`aac`, `+faststart`, matching resolution/fps. All clips become uniform, so the final step can stream-copy.
4. **Final concatenate** (`render_final()`): reuse the concat-list pattern from `_combine_clips()` (`recorder.py:449-469`) for `preroll.mp4` + overlaid clips, writing to a temporary target `highlights_overlay.mp4` **never** to the existing `highlights.mp4`. Only after that render succeeds: rename raw `highlights.mp4` → `highlights_raw.mp4` (if it exists), then rename `highlights_overlay.mp4` → `highlights.mp4`. If rendering fails, leave the raw output at `highlights.mp4` untouched and clean up the temporary file. The single-clip path at `recorder.py:436-442` never invokes FFmpeg and may produce `highlights.<native ext>` instead, so "raw combine may not exist" is a normal case: the renderer uses the copied clip directly and simply produces the new `highlights.mp4`.
5. Add one post-combine hook in `run()` and call it from **all three** `_combine_clips()` branches (`recorder.py:547`, `:557`, `:564`), passing the `force` flag and the raw output path. Only render when `overlay_enabled`, there is at least one clip, and not stopped (or `force=True` after a safe stop). Use `_run_ffmpeg()` (`recorder.py:398-431`) for every invocation. Render stages intentionally use the default `interruptible=False`: like the current combine, a stopped run still finishes its final video; the timeout in `_run_ffmpeg()` is the safety net. The B-roll and recording phases remain cancellable via `stop()`. Emit status messages for each stage and include per-stage success flags in the manifest.
6. Keep all text escaping in one helper: ASS escapes (`{`, `}`, `\`, newlines), Windows path escaping for the `ass` filter, and a font family/directory pair resolved from `overlay_font_family`/`overlay_fonts_dir`. Never interpolate a user string straight into a shell command.

Optional follow-on (not in the first slice): a **"Re-render overlays"** button that rebuilds `highlights.mp4` from `highlight_manifest.json` and original clips without touching iRacing. The manifest must store the render plan above to make this possible later.

---

## Phase 5 — GUI and manifest

Files: `app/gui/main_window.py`, `app/core/recorder.py`, `README.md`.

- Complete the **"Overlay"** settings group (event name lands in Phase 1): enabled checkbox, intro length, B-roll enabled, B-roll camera group/index/start frame/seconds, leaderboard enabled/rows, font family/directory, and timing offset. Wire into `_apply_settings()` (`main_window.py:258`), `_settings_from_ui()` (`275`), and pass values into `NativeRecorder` at the recording call site (`~703-712`).
- **Repurpose the existing `Driver` column** at index 3 of the event table (`main_window.py:198-201`, populated at `:584`) into an editable `Drivers` field holding comma-separated names. Seed it from `Incident.driver_names` when set, else from `driver_name` (camera driver), plus `car_idx_b` mapped through `driver_names()` for near-miss hints. Official markers expose only one `CamCarIdx` (`sdk_client.py:723-732`), so additional names are manual. Make only that cell editable (`Qt.ItemFlag.ItemIsEditable`), and write `itemChanged` values back to the incident behind an update guard so table refreshes do not overwrite user edits. No column indices shift; update the header/assertions in `tests/test_gui_table.py:69-89` only.
- Extend the manifest (`recorder.py:382-396`) with `track_name`, `event_name`, `overlay_settings`, `broll_clip`, `render_plan`, and per-clip cues/status. Bump the manifest schema with a `schema_version` field; older manifests stay readable by the existing tooling.
- Update `README.md` output/workflow sections: new artifacts (`preroll.mp4`, `highlights_raw.mp4`, `.ass` files), FFmpeg/libass requirement for overlays, real-time B-roll cost, and the fact that leaderboard coverage is limited to recorded clips.

---

## Phase 6 — Tests and verification

Framework is plain `unittest` (`python -m unittest discover -s tests`); follow the existing fake-SDK/fake-gateway patterns.

- `tests/test_sdk_metadata.py` (new): `WeekendInfo` as dict and as object, missing fields, fallback order for display/config names; camera command construction, including the negative `csMode` masking rule already used at `sdk_client.py:349`, and preservation of `CamCameraState` bits when toggling auto-shot.
- `tests/test_standings.py` (new): synthetic `CarIdxPosition` sequences → snapshots and lead changes; ignore zero/missing positions, require two-sample confirmation for every identity change (including a simulated start/finish crossing), duplicate change suppression, top-N ordering.
- `tests/test_overlay_renderer.py` (new): ASS cue generation and escaping for quotes, braces, commas, newlines and Unicode; cue timing from frames; ffmpeg command shape and font family/-fontsdir arguments; patched `_run_ffmpeg` (pattern in `tests/test_recorder_flow.py:657-694`) for intro/clip/final stages and failure fallback.
- `tests/test_recorder_flow.py` (existing): B-roll pass success/failure/non-fatal behavior, sampler invoked during `_wait_for_end_frame`, render hook invoked from all three combine branches, single-clip path, cancellation (`force=True`) path, raw output preserved when rendering fails, manifest contents.
- `tests/test_settings_and_launcher.py`: round-trip of new settings and defaults when loading old settings JSON.
- `tests/test_gui_table.py`: updated header expectation and editable-driver-cell persistence (column count unchanged).
- `tests/test_gui_status.py`: status log/preflight text for detected track and render-failure warning; patch new workers the same way as existing ones.
- Manual acceptance check on a real replay: set a custom event name, select two incidents with a lead change between them (including one crossing the start/finish line), record, and confirm intro → B-roll → titles → leaderboard refresh → driver names; then rerun with FFmpeg hidden from `PATH` and confirm native clips and manifest survive.

## Risks to resolve during implementation

1. **Camera control is the least certain piece.** The SDK offers leader/incident/driver focus, not a documented "track overview" mode. B-roll therefore means "leader-focused scenic/track camera chosen by the user", with configurable group/index and a graceful fallback. Verify `cam_set_state` can actually disable auto-shot on the target iRacing build; if not, document that the user must preset the camera in iRacing before recording.
2. **Frame-to-video-time drift.** Native capture starts before playback and includes a settle delay. `overlay_time_offset` and saved cue times in the manifest are the escape hatch; test against a real clip early.
3. **FFmpeg build differences.** `libass` is normally present but not guaranteed; keep a `drawtext` fallback or skip overlays with a clear log message. All clips must be transcoded to a uniform format before stream-copy concatenation.
4. **Extra wall-clock time.** The B-roll pass records in real time and native WMV clips must be re-encoded for burn-in. Recording/B-roll stays cancellable with `stop()`; the final render intentionally finishes like the existing combine (non-interruptible, bounded by `_run_ffmpeg()` timeouts), so progress messages must make that clear.
5. **Optional FFmpeg today, required for overlays.** Never make a missing renderer destroy the recording: raw combine and native clips remain the fallback, and the raw output is only renamed after a successful overlay render.

## Suggested implementation order

1. Metadata + settings + model changes (Phase 1) — no behavior change yet; includes the minimal event-name field needed by preflight.
2. Renderer and manifest (Phase 4 core) with synthetic clips, so overlays can be validated without iRacing.
3. B-roll capture + leaderboard sampling (Phases 2–3), feeding the renderer.
4. Remaining GUI surfaces (Phase 5) and documentation.
5. Full test sweep and a real-replay acceptance run (Phase 6).
