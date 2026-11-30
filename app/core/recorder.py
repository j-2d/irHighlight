from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QThread, Signal

from .ffmpeg import find_ffmpeg
from .manifest import CURRENT_SCHEMA_VERSION
from .models import ClipOverlay, Incident, RenderPlan, ReplayState, replay_order_key
from .overlay_renderer import OverlayRenderer
from .sdk_client import (
    IRacingConnectionError,
    IRacingGateway,
    wait_for_frame,
    wait_for_seek,
    wait_until_paused,
)
from .settings import default_video_dir, legacy_video_dir, same_path
from .standings import StandingsSampler


# iRacing writes WMV by default; include the other common container types so
# a configured third-party encoder or renamed clip is still detected.
VIDEO_EXTENSIONS = {".wmv", ".mp4", ".mov", ".avi", ".mkv", ".m4v", ".mpeg", ".mpg"}

# Distinguishes an absent camera reading from a real zero in replay telemetry.
_CAMERA_VALUE_MISSING = object()


class NativeVideoWatcher:
    """Detect a completed video written by iRacing's own video recorder."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def snapshot(self) -> dict[Path, tuple[int, int]]:
        entries: dict[Path, tuple[int, int]] = {}
        if not self.directory.exists():
            return entries
        for path in self.directory.iterdir():
            if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            try:
                stat = path.stat()
                entries[path] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
        return entries

    def wait_for_new_file(
        self,
        before: dict[Path, tuple[int, int]],
        *,
        timeout: float = 90.0,
        stable_for: float = 1.5,
        stop_requested=None,
        capture_started_at: float | None = None,
        cancel_grace: float = 10.0,
    ) -> Path | None:
        """Return the newest post-capture file once its signature is stable."""

        deadline = time.monotonic() + max(1.0, timeout)
        # Allow a small filesystem timestamp tolerance: on Windows/NTFS a freshly
        # written clip can have an mtime slightly earlier than the capture-start
        # clock sample, which would wrongly reject a valid Native clip.
        min_mtime_ns = (
            int(capture_started_at * 1_000_000_000) - 5_000_000
            if capture_started_at is not None else None
        )
        candidate: Path | None = None
        candidate_signature: tuple[int, int] | None = None
        unchanged_since: float | None = None
        cancellation_started: float | None = None

        while time.monotonic() < deadline:
            if stop_requested and stop_requested():
                if cancellation_started is None:
                    cancellation_started = time.monotonic()
                elif time.monotonic() - cancellation_started >= max(0.0, cancel_grace):
                    # Preserve the final flush even if it is still growing.
                    return candidate
            current = self.snapshot()
            changed = [
                (path, signature)
                for path, signature in current.items()
                if (path not in before or before[path] != signature)
                and (min_mtime_ns is None or signature[0] >= min_mtime_ns)
            ]
            if changed:
                changed.sort(key=lambda item: item[1][0], reverse=True)
                newest, signature = changed[0]
                if newest != candidate or signature != candidate_signature:
                    candidate = newest
                    candidate_signature = signature
                    unchanged_since = time.monotonic()
                elif unchanged_since is not None and time.monotonic() - unchanged_since >= stable_for:
                    return candidate
            # Do not abandon the final file just because the user cancelled:
            # iRacing may still be flushing the capture after EndVideoCapture.
            time.sleep(0.20)
        if candidate is not None and cancellation_started is not None:
            return candidate
        if (
            candidate is not None
            and unchanged_since is not None
            and time.monotonic() - unchanged_since >= stable_for
        ):
            return candidate
        return None


class NativeRecorder(QThread):
    """Record reviewed replay events with iRacing's native video capture API."""

    status = Signal(str)
    progress = Signal(int, int)
    event_done = Signal(object)
    error = Signal(str)
    done = Signal(str)
    cancelled = Signal(str)

    def __init__(
        self,
        incidents: list[Incident],
        pre_roll: float,
        post_roll: float,
        output_dir: str,
        parent=None,
        *,
        video_dir: str | None = None,
        auto_camera: bool = True,
        camera_group: int = 1,
        camera_index: int = 0,
        settle_seconds: float = 0.45,
        gateway_factory=IRacingGateway,
        event_name: str = "",
        overlay_enabled: bool = False,
        intro_seconds: float = 5.0,
        broll_enabled: bool = False,
        broll_camera_group: int = 1,
        broll_camera_index: int = 0,
        broll_start_frame: int = 0,
        broll_seconds: float = 5.0,
        broll_time_offset: float = 0.0,
        leaderboard_enabled: bool = True,
        leaderboard_rows: int = 5,
        overlay_font_family: str = "Arial",
        overlay_fonts_dir: str = "",
        overlay_time_offset: float = 0.0,
        overlay_width: int = 0,
        overlay_height: int = 0,
        overlay_fps: int = 0,
        seek_timeout: float = 12.0,
        seek_attempts: int = 3,
    ):
        super().__init__(parent)
        self.incidents = incidents
        self.pre_roll = max(0.0, float(pre_roll))
        self.post_roll = max(0.0, float(post_roll))
        self.output_dir = Path(output_dir).expanduser()
        self.video_dir = Path(video_dir or default_video_dir()).expanduser()
        self.fallback_video_dir = self._fallback_video_dir(self.video_dir)
        self.auto_camera = auto_camera
        self.camera_group = max(1, int(camera_group))
        self.camera_index = max(0, int(camera_index))
        self.settle_seconds = max(0.0, float(settle_seconds))
        # Keep a small floor so timeout paths stay testable without allowing
        # a zero or negative wait.
        self.seek_timeout = max(0.1, float(seek_timeout))
        self.seek_attempts = max(1, int(seek_attempts))
        self.gateway_factory = gateway_factory
        # Overlays default off for callers that only expect native clips. The
        # GUI passes every field from AppSettings explicitly.
        self.event_name = str(event_name or "")
        self.overlay_enabled = bool(overlay_enabled)
        self.intro_seconds = max(0.0, min(30.0, float(intro_seconds)))
        self.broll_enabled = bool(broll_enabled)
        self.broll_camera_group = max(1, int(broll_camera_group))
        self.broll_camera_index = max(0, int(broll_camera_index))
        self.broll_start_frame = max(0, int(broll_start_frame))
        self.broll_seconds = max(1.0, min(30.0, float(broll_seconds)))
        self.broll_time_offset = float(broll_time_offset)
        self.leaderboard_enabled = bool(leaderboard_enabled)
        self.leaderboard_rows = max(3, min(12, int(leaderboard_rows)))
        self.overlay_time_offset = float(overlay_time_offset)
        self.overlay_settings = SimpleNamespace(
            intro_seconds=self.intro_seconds,
            broll_time_offset=self.broll_time_offset,
            leaderboard_rows=self.leaderboard_rows,
            overlay_font_family=str(overlay_font_family or "Arial"),
            overlay_fonts_dir=str(overlay_fonts_dir or ""),
            overlay_time_offset=self.overlay_time_offset,
            overlay_width=max(0, int(overlay_width)),
            overlay_height=max(0, int(overlay_height)),
            overlay_fps=max(0, int(overlay_fps)),
        )
        self._stop = False
        self._capture_active = False
        self.was_cancelled = False
        self._clips: list[Path] = []
        self._clip_sources: list[tuple[Incident, Path]] = []
        self._run_timestamp = time.strftime("%Y%m%d_%H%M%S")
        self.broll_path: Path | None = None
        self.track_name = ""
        self._driver_names: dict[int, str] = {}
        self._standings_sampler: StandingsSampler | None = None
        self._render_plan: RenderPlan | None = None
        self._render_report: dict = {
            "attempted": False,
            "intro_ok": False,
            "rendered_clips": [],
            "final_ok": False,
            "output": None,
            "error": "",
            "failed_stages": [],
        }
        self._overlay_rendered = False
        # Strict output contract state. Overlays promise a Final video;
        # Native-only mode is diagnostic and promises only Native clips and a
        # Combined video. A run succeeds only when every promised stage works.
        self.output_mode = "overlays" if self.overlay_enabled else "native_only"
        self.run_status = "unknown"
        self.stages: dict[str, str] = {
            "native_clips": "unknown",
            "combined_video": "unknown",
            "presentation": "unknown",
        }
        self.combined_output: Path | None = None
        self.final_output: Path | None = None
        self.failure_message = ""

    @staticmethod
    def _fallback_video_dir(configured: Path) -> Path | None:
        """Recover a clip when a saved setting still uses the old default.

        iRacing writes to the Windows Documents folder, which is commonly
        redirected into OneDrive. A settings file created before that default
        was fixed keeps the old non-OneDrive path, so watch the current default
        as a fallback instead of declaring a successful capture missing.
        """

        current = Path(default_video_dir()).expanduser()
        legacy = Path(legacy_video_dir()).expanduser()
        # The OneDrive Documents folder is the signal: iRacing will write clips
        # there even before the videos child exists on a fresh install.
        if (
            same_path(configured, legacy)
            and not same_path(current, configured)
            and current.parent.is_dir()
        ):
            return current
        return None

    def stop(self) -> None:
        self._stop = True

    @staticmethod
    def _event_frame(incident: Incident) -> int:
        if incident.frame is not None:
            return max(0, int(incident.frame))
        # Compatibility for events saved by the pre-frame MVP. The UI labels
        # these as approximate because session time can reset between sessions.
        return max(0, round(incident.time * 60))

    @staticmethod
    def _update_recording_metadata(incident: Incident, values: dict[str, object]) -> None:
        if not isinstance(incident.metadata.get("recording"), dict):
            incident.metadata["recording"] = {}
        incident.metadata["recording"].update(values)

    def _seek_and_wait(
        self,
        gateway: IRacingGateway,
        target_frame: int,
        index: int,
        total: int,
        failure_message: str,
        label: str | None = None,
    ) -> ReplayState | None:
        """Seek with bounded retries, tolerating a settled late landing.

        A broadcast can be dropped, but it can also still be in progress when
        the wait expires. Re-sending over a moving play head can retarget that
        seek, so only re-broadcast once the head has stopped.
        """

        prefix = label or f"Clip {index}/{total}"
        last_state: ReplayState | None = None
        deadline = time.monotonic() + self.seek_timeout * self.seek_attempts
        resend = True
        for attempt in range(1, self.seek_attempts + 1):
            if self._stop:
                return None
            try:
                before = gateway.replay_state()
                last_state = before
            except Exception:
                before = None
            broadcast_sent = resend
            if resend:
                gateway.seek_absolute_frame(target_frame)
            remaining = max(0.1, deadline - time.monotonic())
            # Each attempt gets a full seek window; otherwise a slow first seek
            # would consume the whole retry budget and leave no room to recover.
            attempt_timeout = min(self.seek_timeout, remaining)
            state = wait_for_seek(
                gateway,
                target_frame,
                timeout=attempt_timeout,
                stop_requested=lambda: self._stop,
            )
            if state is not None:
                offset = abs(state.frame - target_frame)
                # An inexact landing equal to the pre-seek frame means the
                # broadcast was dropped and the play head simply stayed put.
                if offset <= 2 or not broadcast_sent or before is None or state.frame != before.frame:
                    if offset > 2:
                        self.status.emit(
                            f"{prefix}: seek settled at frame {state.frame:,} "
                            f"instead of target {target_frame:,}."
                        )
                    return state
            if self._stop:
                return None
            try:
                last_state = gateway.replay_state()
            except Exception:
                last_state = None
            # A moving head still has a seek in progress; keep waiting without
            # issuing another broadcast over it.
            if before is None or last_state is None:
                # An unreadable sample is not evidence of a stalled seek; keep
                # waiting instead of broadcasting over a possibly moving head.
                resend = False
            else:
                resend = last_state.frame == before.frame
            if attempt < self.seek_attempts:
                verb = "retrying" if resend else "waiting for the seek to settle"
                self.status.emit(
                    f"{prefix}: seek to frame {target_frame:,} did not settle; "
                    f"{verb} ({attempt}/{self.seek_attempts})…"
                )
        actual = last_state.frame if last_state is not None else "unknown"
        raise IRacingConnectionError(
            f"{failure_message} (target frame {target_frame}, replay at {actual})"
        )

    @staticmethod
    def _safe_component(value: str) -> str:
        allowed = "".join(character if character.isalnum() or character in "-_" else "_" for character in value)
        return allowed.strip("_")[:48] or "event"

    @staticmethod
    def _available_path(desired: Path) -> Path:
        if not desired.exists():
            return desired
        index = 1
        while True:
            candidate = desired.with_name(f"{desired.stem}_{index}{desired.suffix}")
            if not candidate.exists():
                return candidate
            index += 1

    def _wait_for_end_frame(
        self,
        gateway: IRacingGateway,
        end_frame: int,
        start_frame: int,
        *,
        handoff_frame: int | None = None,
        handoff_callback=None,
        sampler: StandingsSampler | None = None,
        samples: list | None = None,
        driver_names: dict[int, str] | None = None,
        incident: Incident | None = None,
        camera_reapply: Callable[[], None] | None = None,
    ) -> tuple[bool, dict[str, object]]:
        expected_duration = max(1.0, (end_frame - start_frame) / 60.0)
        deadline = time.monotonic() + expected_duration + 25.0
        last_frame: int | None = None
        last_change = time.monotonic()
        zero_end_polls = 0
        handoff_result: dict[str, object] = {}
        handoff_done = handoff_frame is None
        last_camera_reapply = 0.0
        while time.monotonic() < deadline:
            if self._stop:
                return False, handoff_result
            state = gateway.replay_state()
            if not handoff_done and handoff_frame is not None and state.frame >= handoff_frame:
                if handoff_callback is not None:
                    try:
                        result = handoff_callback(state)
                        if isinstance(result, dict):
                            handoff_result = result
                    except Exception as exc:
                        handoff_result = {"handoff_applied": False, "handoff_error": str(exc)}
                        self.status.emit(f"Camera handoff failed: {exc}")
                handoff_done = True
            if (
                camera_reapply is not None
                and state.is_playing
                and time.monotonic() - last_camera_reapply >= 2.0
            ):
                try:
                    camera_reapply()
                except Exception:
                    pass
                last_camera_reapply = time.monotonic()
            if sampler is not None and state.is_playing:
                # Sampling shares the recording poll loop; no second SDK
                # connection or polling thread is needed. It runs alongside
                # the race-start camera handoff on the very same replay poll.
                try:
                    snapshot = sampler.sample(
                        gateway,
                        driver_names or {},
                        frame_offset=start_frame,
                        max_rows=self.leaderboard_rows,
                    )
                    if snapshot is not None:
                        if samples is not None:
                            samples.append(snapshot)
                        if incident is not None:
                            change = sampler.feed(snapshot)
                            if change is not None:
                                incident.lead_changes.append(change)
                except Exception:
                    pass
            if state.frame >= end_frame:
                return True, handoff_result
            # A single zero can be a transient SDK reading; require two
            # consecutive polls before treating it as the end of the tape.
            if state.frame_end == 0 and state.frame > start_frame:
                zero_end_polls += 1
                if zero_end_polls >= 2:
                    return True, handoff_result
            else:
                zero_end_polls = 0
            if state.frame != last_frame:
                last_frame = state.frame
                last_change = time.monotonic()
            elif time.monotonic() - last_change > 12.0:
                raise IRacingConnectionError("Replay stopped advancing while a clip was recording.")
            time.sleep(0.05)
        raise IRacingConnectionError("Timed out waiting for the replay clip to reach its end frame.")

    def _copy_clip(self, source: Path, index: int, incident: Incident) -> Path:
        stem = self._safe_component(incident.kind.lower())
        destination = self._available_path(
            self.output_dir / f"clip_{index:03d}_{stem}{source.suffix.lower()}"
        )
        shutil.copy2(source, destination)
        return destination

    def _usable_native_clip(self, incident: Incident) -> Path | None:
        """Return an existing Native clip that can be reused for a retry.

        A successful retry keeps Native clips that are still usable instead of
        rerecording them. The original path is stored in metadata because a
        previous run may have rewritten output_path to a Combined/Final video.
        """
        status = str(getattr(incident, "recording_status", "") or "")
        if status not in {"Recorded", "Recorded (partial)"}:
            return None
        metadata = incident.metadata if isinstance(getattr(incident, "metadata", None), dict) else {}
        candidates: list[Path] = []
        native_raw = metadata.get("native_clip_path")
        if native_raw:
            candidates.append(Path(str(native_raw)).expanduser())
        output_raw = incident.output_path
        if output_raw:
            output_path = Path(str(output_raw)).expanduser()
            # A Combined/Final video path is never a reusable Native clip.
            if output_path not in candidates and output_path.name.startswith("clip_"):
                candidates.append(output_path)
        for path in candidates:
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return path
            except OSError:
                continue
        return None

    def _apply_camera(self, gateway: IRacingGateway, incident: Incident, index: int, total: int) -> None:
        self.status.emit(f"Clip {index}/{total}: applying iRacing camera for incident car…")
        try:
            gateway.set_auto_shot(self.auto_camera)
        except IRacingConnectionError:
            pass
        fallback = False
        try:
            applied = gateway.set_car_camera(incident.car_idx, self.camera_group, self.camera_index)
            if applied is False:
                self.status.emit(
                    f"Clip {index}/{total}: no iRacing car number for car index "
                    f"{incident.car_idx}; using the configured incident camera."
                )
                fallback = True
        except IRacingConnectionError as auto_error:
            self.status.emit(
                f"Clip {index}/{total}: car camera unavailable ({auto_error}); "
                "using the configured incident camera."
            )
            fallback = True
        if fallback:
            try:
                gateway.set_incident_camera(self.camera_group, self.camera_index)
            except IRacingConnectionError as incident_error:
                self.status.emit(
                    f"Clip {index}/{total}: configured incident camera unavailable "
                    f"({incident_error}); continuing without a camera change."
                )

    @staticmethod
    def _camera_plan(incident: Incident) -> dict | None:
        plan = incident.metadata.get("camera_plan") if isinstance(incident.metadata, dict) else None
        return plan if isinstance(plan, dict) else None

    def _apply_camera_plan_start(
        self, gateway: IRacingGateway, incident: Incident, index: int, total: int
    ) -> dict[str, object]:
        plan = self._camera_plan(incident) or {}
        start = plan.get("start_camera") if isinstance(plan.get("start_camera"), dict) else {}
        group = max(1, int(start.get("group", self.camera_group)))
        camera_index = max(0, int(start.get("camera_index", self.camera_index)))
        car_idx = incident.car_idx
        self.status.emit(
            f"Clip {index}/{total}: applying race-start camera group {group}, camera {camera_index}…"
        )
        try:
            gateway.set_camera(group=group, camera=camera_index, car_idx=car_idx)
            return {"start_camera_applied": True, "start_camera": {"group": group, "camera_index": camera_index}}
        except IRacingConnectionError as exc:
            self.status.emit(
                f"Clip {index}/{total}: race-start camera unavailable ({exc}); falling back to configured incident camera."
            )
            self._apply_camera(gateway, incident, index, total)
            return {
                "start_camera_applied": False,
                "start_camera_error": str(exc),
                "start_camera_fallback": "incident_camera",
            }

    def _handoff_trigger_frame(self, incident: Incident, start_frame: int, end_frame: int) -> int | None:
        plan = self._camera_plan(incident)
        if not plan:
            return None
        trigger = plan.get("handoff_trigger")
        if not isinstance(trigger, dict):
            return None
        frame = trigger.get("frame")
        if frame is None:
            return None
        try:
            target = int(frame)
        except (TypeError, ValueError):
            return None
        return max(start_frame, min(end_frame, target))

    def _apply_camera_handoff(
        self, gateway: IRacingGateway, incident: Incident, index: int, total: int
    ) -> dict[str, object]:
        plan = self._camera_plan(incident) or {}
        handoff = str(plan.get("handoff", "none"))
        if handoff != "incident_auto_shot":
            return {"handoff": handoff, "handoff_applied": False}
        group = max(1, int((plan.get("handoff_camera") or {}).get("group", self.camera_group)))
        camera_index = max(0, int((plan.get("handoff_camera") or {}).get("camera_index", self.camera_index)))
        car_idx = incident.car_idx
        self.status.emit(f"Clip {index}/{total}: switching to incident auto-shot at handoff trigger…")
        try:
            gateway.set_auto_shot_camera(group=group, camera=camera_index, car_idx=car_idx)
            return {
                "handoff": handoff,
                "handoff_applied": True,
                "handoff_camera": {"group": group, "camera_index": camera_index},
            }
        except IRacingConnectionError as exc:
            self.status.emit(f"Clip {index}/{total}: handoff camera failed ({exc}); keeping current camera.")
            return {"handoff": handoff, "handoff_applied": False, "handoff_error": str(exc)}
    @staticmethod
    def _camera_snapshot(gateway: IRacingGateway) -> dict[str, int | None]:
        """Read the camera state so B-roll and the whole run can restore it.

        Missing telemetry is ``None``, not a plausible default such as zero, so
        a gateway that cannot report the camera is not sent invented broadcasts.
        """

        def read(key: str) -> int | None:
            method = getattr(gateway, "value", None)
            if not callable(method):
                return None
            try:
                raw = method(key, _CAMERA_VALUE_MISSING)
            except Exception:
                return None
            if raw is _CAMERA_VALUE_MISSING or raw is None:
                return None
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None

        return {
            "state": read("CamCameraState"),
            "group": read("CamGroupNumber"),
            "camera": read("CamCameraNumber"),
            "car_idx": read("CamCarIdx"),
        }

    def _restore_camera(
        self, gateway: IRacingGateway, saved: dict[str, int | None], *, scope: str,
        group_fallback: int | None = None,
    ) -> None:
        """Best-effort camera restoration, logging every failure it meets.

        Missing readings are skipped rather than broadcast as defaults. Simple
        gateways may not expose every broadcast; ``getattr`` guards keep those
        calls optional while still restoring what the gateway supports.
        """

        fallback = self.camera_group if group_fallback is None else group_fallback
        state = saved["state"]
        if state is not None:
            method = getattr(gateway, "set_camera_state", None)
            if callable(method):
                try:
                    method(state)
                except Exception as exc:
                    self.status.emit(f"Could not restore the camera state {scope}: {exc}")

        car_idx = saved["car_idx"]
        group = saved["group"]
        camera = saved["camera"]
        if any(value is not None for value in (car_idx, group, camera)):
            method = getattr(gateway, "set_car_camera", None)
            if callable(method):
                args = (
                    car_idx if car_idx is not None and car_idx >= 0 else None,
                    group if group is not None and group >= 1 else fallback,
                    max(0, camera) if camera is not None else 0,
                )
                try:
                    method(*args)
                except Exception as exc:
                    self.status.emit(f"Could not restore the car camera {scope}: {exc}")

    def _record_broll(
        self, gateway: IRacingGateway, watchers: list[tuple[NativeVideoWatcher, Path]]
    ) -> Path | None:
        """Record a short leader-camera pass for the animated intro.

        This is best-effort: any camera/capture failure leaves the highlight
        run intact and the renderer falls back to a plain title card.
        """

        if not self.broll_enabled:
            self.status.emit(
                "B-roll skipped: B-roll is disabled in settings; "
                "the Intro will use a plain title sequence."
            )
            return None
        if not self.overlay_enabled:
            # The saved B-roll preference stays intact for later overlay runs;
            # native-only runs have no Final video for the footage to feed.
            self.status.emit(
                "B-roll skipped: Native-only mode produces no Final video, "
                "so no B-roll pass is recorded."
            )
            return None
        self.broll_path = None
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.status.emit("Recording B-roll intro footage with the configured replay camera…")
        saved = self._camera_snapshot(gateway)
        capture_started_at: float | None = None
        ui_hidden = False
        try:
            try:
                gateway.set_ui_hidden(True)
                ui_hidden = True
            except IRacingConnectionError as exc:
                self.status.emit(f"B-roll: could not hide iRacing overlay ({exc}); recording with overlay.")
            try:
                auto_shot = getattr(gateway, "set_auto_shot", None)
                if callable(auto_shot):
                    auto_shot(False)
                leader_camera = getattr(gateway, "set_leader_camera", None)
                if callable(leader_camera):
                    leader_camera(self.broll_camera_group, self.broll_camera_index)
            except IRacingConnectionError as exc:
                self.status.emit(
                    f"Leader camera was unavailable ({exc}); recording the current iRacing camera."
                )

            start_frame = self.broll_start_frame
            end_frame = start_frame + round(self.broll_seconds * 60)
            paused = wait_until_paused(gateway, stop_requested=lambda: self._stop)
            if paused is None:
                if self._stop:
                    return None
                raise IRacingConnectionError(
                    "B-roll: the replay is still playing after pause; "
                    "pause it in iRacing before recording."
                )
            reached = self._seek_and_wait(
                gateway,
                start_frame,
                index=1,
                total=1,
                failure_message="Timed out while seeking the B-roll start frame.",
                label="B-roll",
            )
            if reached is None:
                return None
            if self.settle_seconds:
                time.sleep(self.settle_seconds)
            before = [watcher.snapshot() for watcher, _directory in watchers]
            folders = " and ".join(str(directory) for _watcher, directory in watchers)
            self.status.emit(f"B-roll: recording {self.broll_seconds:g}s from {folders}…")
            capture_started_at = time.time()
            gateway.start_video_capture()
            self._capture_active = True
            reached_end = False
            try:
                active_check = getattr(gateway, "vidcap_active", None)
                if callable(active_check):
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and not bool(active_check()):
                        time.sleep(0.05)
                    if not bool(active_check()):
                        raise IRacingConnectionError("iRacing did not start B-roll video capture.")
                if self.settle_seconds:
                    time.sleep(self.settle_seconds)
                gateway.play()
                reached_end, _handoff = self._wait_for_end_frame(gateway, end_frame, start_frame)
            finally:
                try:
                    gateway.pause()
                finally:
                    if self._capture_active:
                        gateway.end_video_capture()
                        self._capture_active = False
            if not reached_end or self._stop:
                self.status.emit("B-roll capture stopped early; continuing without intro footage.")
                return None

            source: Path | None = None
            source_dir: Path | None = None
            for position, (watcher, directory) in enumerate(watchers):
                timeout = max(45.0, self.post_roll + 60.0) if position == 0 else 10.0
                candidate = watcher.wait_for_new_file(
                    before[position],
                    timeout=timeout,
                    stop_requested=lambda: self._stop,
                    capture_started_at=capture_started_at,
                )
                if candidate is not None and candidate.exists():
                    source = candidate
                    source_dir = directory
                    break
            if source is None or source_dir is None:
                self.status.emit("No B-roll file was detected; continuing without intro footage.")
                return None
            number = 1
            destination = self.output_dir / f"broll_{number}{source.suffix.lower()}"
            while destination.exists():
                number += 1
                destination = self.output_dir / f"broll_{number}{source.suffix.lower()}"
            shutil.copy2(source, destination)
            self.broll_path = destination
            self.status.emit(f"B-roll saved: {destination}")
            return destination
        except Exception as exc:
            self.status.emit(f"B-roll capture was unavailable ({exc}); continuing without it.")
            return None
        finally:
            if self._capture_active:
                try:
                    gateway.pause()
                    gateway.end_video_capture()
                except Exception:
                    pass
                self._capture_active = False
            if ui_hidden:
                try:
                    gateway.set_ui_hidden(False)
                except Exception as exc:
                    self.status.emit(f"Could not restore iRacing overlay after B-roll: {exc}")
            self._restore_camera(
                gateway, saved, scope="after B-roll", group_fallback=self.broll_camera_group
            )

    def _record_one(
        self,
        gateway: IRacingGateway,
        watchers: list[tuple[NativeVideoWatcher, Path]],
        incident: Incident,
        index: int,
        total: int,
    ) -> Path | None:
        # Older gateways/test doubles do not expose these booleans; only fail
        # fast when a real gateway explicitly reports capture as disabled.
        enabled = getattr(gateway, "vidcap_enabled", None)
        if callable(enabled) and not bool(enabled()):
            raise IRacingConnectionError(
                "Native video capture is disabled in iRacing. Enable video capture in "
                "iRacing's video settings and verify the configured video folder "
                f"({self.video_dir}) before recording."
            )
        event_frame = self._event_frame(incident)
        pre_frames = round(self.pre_roll * 60)
        post_frames = round(self.post_roll * 60)
        start_frame = max(0, event_frame - pre_frames)
        end_frame = event_frame + post_frames
        if incident.frame is None:
            self.status.emit(
                f"Clip {index}/{total}: using an approximate frame for a legacy event."
            )
        self.status.emit(
            f"Clip {index}/{total}: seeking frame {start_frame:,} "
            f"(incident at {event_frame:,})…"
        )
        camera_plan = self._camera_plan(incident)
        camera_execution: dict[str, object] = {"plan": camera_plan} if camera_plan else {}
        handoff_frame = self._handoff_trigger_frame(incident, start_frame, end_frame)

        paused = wait_until_paused(gateway, stop_requested=lambda: self._stop)
        if paused is None:
            if self._stop:
                return None
            raise IRacingConnectionError(
                f"Clip {index}/{total}: the replay is still playing after pause; "
                "pause it in iRacing before recording."
            )
        # iRacing's special "at incident" camera target is most reliable when
        # selected while the replay head is actually on that marker. Select it
        # there, then rewind to the requested pre-roll without changing focus.
        if camera_plan is None and start_frame != event_frame:
            at_event = self._seek_and_wait(
                gateway,
                event_frame,
                index,
                total,
                f"Timed out while selecting the camera for clip {index}.",
            )
            if at_event is None or self._stop:
                return None
            if abs(at_event.frame - event_frame) > 2:
                self._update_recording_metadata(incident, {
                    "camera_seek_target_frame": event_frame,
                    "camera_seek_actual_frame": at_event.frame,
                    "camera_seek_inexact": True,
                })
            self._apply_camera(gateway, incident, index, total)

        reached_start = self._seek_and_wait(
            gateway,
            start_frame,
            index,
            total,
            f"Timed out while seeking clip {index}.",
        )
        if reached_start is None:
            return None
        if self._stop:
            return None
        if abs(reached_start.frame - start_frame) > 2:
            self._update_recording_metadata(incident, {
                "seek_target_frame": start_frame,
                "seek_actual_frame": reached_start.frame,
                "seek_inexact": True,
            })

        if camera_plan is not None:
            camera_execution.update(self._apply_camera_plan_start(gateway, incident, index, total))
        elif start_frame == event_frame:
            self._apply_camera(gateway, incident, index, total)
        if camera_plan is None:
            # Re-apply right before capture/play; iRacing can snap focus back during
            # seek/pause transitions, which caused later clips to stay on one car.
            self._apply_camera(gateway, incident, index, total)
        if self.settle_seconds:
            time.sleep(self.settle_seconds)

        before = [watcher.snapshot() for watcher, _directory in watchers]
        extensions = ", ".join(sorted(VIDEO_EXTENSIONS))
        folders = " and ".join(str(directory) for _watcher, directory in watchers)
        self.status.emit(
            f"Clip {index}/{total}: watching {folders} for new video files ({extensions})."
        )
        self.status.emit(f"Clip {index}/{total}: starting native iRacing video capture…")
        capture_started_at = time.time()
        overlay_hidden = False
        try:
            gateway.set_ui_hidden(True)
            overlay_hidden = True
            self._update_recording_metadata(incident, {"ui_hidden_during_capture": True})
        except IRacingConnectionError as exc:
            self.status.emit(f"Clip {index}/{total}: could not hide iRacing overlay ({exc}); recording with overlay.")
            self._update_recording_metadata(incident, {"ui_hidden_during_capture": False, "ui_hide_error": str(exc)})
        try:
            gateway.start_video_capture()
            self._capture_active = True
        except Exception:
            if overlay_hidden:
                try:
                    gateway.set_ui_hidden(False)
                except Exception:
                    pass
            raise
        reached_end = False
        handoff_result: dict[str, object] = {}
        try:
            active_check = getattr(gateway, "vidcap_active", None)
            if callable(active_check):
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not bool(active_check()):
                    time.sleep(0.05)
                if not bool(active_check()):
                    # The try/finally below stops the capture before this
                    # reaches the caller, avoiding a long wait for a file that
                    # iRacing never started writing.
                    raise IRacingConnectionError(
                        "iRacing did not start native video capture. Enable video capture "
                        "in iRacing's video settings and verify the configured video folder "
                        f"({self.video_dir})."
                    )
            if self.settle_seconds:
                time.sleep(self.settle_seconds)
            gateway.play()
            play_start_frame = 0
            try:
                play_start_frame = gateway.replay_state().frame
            except Exception:
                play_start_frame = start_frame
            samples: list = []
            camera_reapply = None
            if camera_plan is None and incident.car_idx is not None and incident.car_idx >= 0:
                def camera_reapply() -> None:
                    try:
                        gateway.set_car_camera(incident.car_idx, self.camera_group, self.camera_index)
                    except Exception:
                        pass

            reached_end, handoff_result = self._wait_for_end_frame(
                gateway,
                end_frame,
                start_frame,
                handoff_frame=handoff_frame,
                handoff_callback=lambda _state: self._apply_camera_handoff(gateway, incident, index, total),
                sampler=self._standings_sampler,
                samples=samples,
                driver_names=self._driver_names,
                incident=incident,
                camera_reapply=camera_reapply,
            )
            incident.metadata["capture_started_at"] = capture_started_at
            incident.metadata["play_start_frame"] = play_start_frame
            incident.metadata["overlay_time_offset"] = self.overlay_time_offset
            incident.metadata["standing_snapshots"] = samples
        finally:
            # Explicit stop is important: toggle commands can accidentally
            # start a second capture after a partial failure.
            try:
                gateway.pause()
            finally:
                if self._capture_active:
                    gateway.end_video_capture()
                    self._capture_active = False
                if overlay_hidden:
                    try:
                        gateway.set_ui_hidden(False)
                    except Exception as exc:
                        self.status.emit(f"Clip {index}/{total}: could not restore iRacing overlay: {exc}")

        if handoff_result:
            camera_execution.update(handoff_result)
        if camera_execution:
            self._update_recording_metadata(incident, camera_execution)

        if not reached_end:
            self.status.emit(f"Clip {index}/{total}: recording stopped early.")

        self.status.emit(f"Clip {index}/{total}: waiting for iRacing to finish the video file…")
        source: Path | None = None
        source_dir: Path | None = None
        for position, (watcher, directory) in enumerate(watchers):
            # The configured folder gets the full flush allowance. A fallback
            # folder only needs to catch a file that has already been written.
            timeout = max(45.0, self.post_roll + 60.0) if position == 0 else 10.0
            candidate = watcher.wait_for_new_file(
                before[position],
                timeout=timeout,
                stop_requested=lambda: self._stop,
                capture_started_at=capture_started_at,
            )
            if candidate is not None and candidate.exists():
                source = candidate
                source_dir = directory
                break
        if source is None or source_dir is None:
            incident.recording_status = "No native file detected"
            self.status.emit(
                "No new native video file was detected. Check iRacing's video capture settings "
                f"and folders: {folders} (watching {extensions})."
            )
            return None
        if not same_path(source_dir, self.video_dir):
            self.status.emit(
                f"Clip {index}/{total}: native file was found in the fallback folder "
                f"{source_dir}. The configured Native video folder ({self.video_dir}) did not "
                "receive it; update that setting before the next run."
            )

        destination = self._copy_clip(source, index, incident)
        incident.output_path = str(destination)
        incident.recording_status = "Recorded" if reached_end else "Recorded (partial)"
        return destination

    def _build_render_plan(self) -> RenderPlan:
        clips: list[ClipOverlay] = []
        for incident, path in self._clip_sources:
            event_frame = self._event_frame(incident)
            snapshots = incident.metadata.get("standing_snapshots") or []
            clips.append(
                ClipOverlay(
                    clip_path=str(path),
                    start_frame=max(0, event_frame - round(self.pre_roll * 60)),
                    end_frame=event_frame + round(self.post_roll * 60),
                    intro_seconds=self.intro_seconds,
                    incident_event_id=incident.event_id,
                    driver_names=list(incident.driver_names or []),
                    lead_changes=list(incident.lead_changes or []),
                    standing_snapshots=list(snapshots),
                )
            )
        return RenderPlan(
            track_name=self.track_name,
            event_name=self.event_name or self.track_name,
            intro_path=str(self.broll_path) if self.broll_path else None,
            clips=clips,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        )

    def _combined_after_render(self, raw_output: Path) -> Path:
        """Find the Combined video after the renderer archived its own copy."""

        expected = raw_output.with_name(
            raw_output.stem + "_raw" + raw_output.suffix
        )
        if expected.exists():
            return expected
        archived = sorted(
            self.output_dir.glob(f"{raw_output.stem}_raw*{raw_output.suffix}")
        )
        return archived[-1] if archived else raw_output

    def _post_combine(
        self, raw_output: Path | None, *, force: bool = False
    ) -> Path | None:
        """Single hook for Overlay presentation after any combine branch."""

        if self._stop and not force:
            # Stop safely gets one forced presentation pass; this early return
            # leaves every stage untouched for the non-forced call.
            return raw_output
        if self.output_mode == "native_only":
            self.stages["presentation"] = "skipped"
            self.status.emit(
                "Overlay stage skipped: Native-only (diagnostic) mode produces no Final video."
            )
            return raw_output
        if self._overlay_rendered:
            return self.final_output
        if not self._clips or raw_output is None:
            self.stages["presentation"] = "failed"
            if not self.failure_message:
                self.failure_message = (
                    "Overlay presentation failed: the Combined video was not available."
                )
            self.status.emit(
                f"{self.failure_message} The Native clips were preserved; "
                "no Final video was created."
            )
            return None

        self._overlay_rendered = True
        self.status.emit("Rendering Overlays for the Final video…")
        self._render_plan = self._build_render_plan()
        renderer = OverlayRenderer(
            self.output_dir,
            self.overlay_settings,
            self.status.emit,
            lambda command, timeout: self._run_ffmpeg(command, timeout, interruptible=False),
        )
        result = renderer.render_all(
            self._render_plan,
            self.incidents,
            self.broll_path,
            raw_output,
            sample_clip=self._clips[0],
        )
        self._render_plan.ffmpeg_version = renderer.ffmpeg_version
        self._render_report = result.to_dict()
        if result.final_ok is not True or result.output is None:
            self.stages["presentation"] = "failed"
            if not self.failure_message:
                self.failure_message = result.error or "Overlay presentation failed."
            self.status.emit(
                f"Overlay presentation failed; no Final video was created. "
                f"The Combined video ({raw_output}) and Native clips were preserved."
            )
            return None

        final_output = Path(result.output)
        reported_combined = getattr(result, "combined_output", None)
        self.combined_output = (
            Path(reported_combined)
            if reported_combined
            else self._combined_after_render(raw_output)
        )
        try:
            raw_resolved = raw_output.resolve()
        except OSError:
            raw_resolved = raw_output
        for incident in self.incidents:
            if not incident.output_path:
                continue
            try:
                resolved = Path(incident.output_path).resolve()
            except OSError:
                resolved = Path(incident.output_path)
            if resolved == raw_resolved:
                incident.output_path = str(final_output)
        self.stages["presentation"] = "success"
        self.final_output = final_output
        self.status.emit(f"Final video created: {final_output}")
        return final_output

    def _write_manifest(self, final_output: Path | None = None) -> Path:
        # The legacy `combined_output` key means the Combined video. Only an
        # actually written overlaid video is recorded as `final_output`.
        manifest = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "cancelled": self.was_cancelled,
            "output_mode": self.output_mode,
            "run_status": self.run_status,
            "stages": dict(self.stages),
            "failure_message": self.failure_message,
            "pre_roll_seconds": self.pre_roll,
            "post_roll_seconds": self.post_roll,
            "native_video_dir": str(self.video_dir),
            "fallback_video_dir": str(self.fallback_video_dir) if self.fallback_video_dir else None,
            "clips": [str(path) for path in self._clips],
            "combined_output": str(self.combined_output) if self.combined_output else None,
            "final_output": str(self.final_output) if self.final_output else None,
            "events": [incident.to_dict() for incident in self.incidents],
            "track_name": self.track_name,
            "event_name": self.event_name,
            "overlay_settings": {
                "overlay_enabled": self.overlay_enabled,
                "intro_seconds": self.intro_seconds,
                "broll_enabled": self.broll_enabled,
                "broll_camera_group": self.broll_camera_group,
                "broll_camera_index": self.broll_camera_index,
                "broll_start_frame": self.broll_start_frame,
                "broll_seconds": self.broll_seconds,
                "broll_time_offset": self.broll_time_offset,
                "leaderboard_enabled": self.leaderboard_enabled,
                "leaderboard_rows": self.leaderboard_rows,
                "overlay_font_family": self.overlay_settings.overlay_font_family,
                "overlay_fonts_dir": self.overlay_settings.overlay_fonts_dir,
                "overlay_time_offset": self.overlay_time_offset,
                "overlay_width": self.overlay_settings.overlay_width,
                "overlay_height": self.overlay_settings.overlay_height,
                "overlay_fps": self.overlay_settings.overlay_fps,
            },
            "broll_clip": str(self.broll_path) if self.broll_path else None,
            "render_plan": asdict(self._render_plan) if self._render_plan else None,
            "render": dict(self._render_report),
        }
        destination = self._available_path(self.output_dir / "highlight_manifest.json")
        destination.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return destination

    def _run_ffmpeg(
        self, command: list[str], timeout: float, *, interruptible: bool = True
    ) -> subprocess.CompletedProcess | None:
        """Run FFmpeg without blocking the worker thread.

        Final highlight combining should complete even when the user pressed
        Stop safely, so completed clips still become a single highlight video.
        Pass interruptible=False for final combine operations that should finish.
        """

        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + max(1.0, float(timeout))
        while True:
            if interruptible and self._stop:
                process.terminate()
                try:
                    process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                return None
            try:
                stdout, stderr = process.communicate(timeout=0.2)
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    return None

    def _cleanup_clips(self) -> None:
        for clip in list(self._clips):
            try:
                clip.unlink(missing_ok=True)
            except OSError as exc:
                self.status.emit(f"Could not delete clip {clip.name}: {exc}")

    def _finalize_combined_output(self, final_output: Path, *, cleanup: bool = True) -> None:
        clip_paths = {str(path.resolve()) for path in self._clips}
        for incident in self.incidents:
            output_path = incident.output_path
            if not output_path:
                continue
            try:
                resolved = str(Path(output_path).resolve())
            except OSError:
                resolved = str(output_path)
            if resolved in clip_paths:
                incident.output_path = str(final_output)
        if cleanup:
            self._cleanup_clips()

    def _combine_clips(self, *, force: bool = False) -> Path | None:
        def succeeded(path: Path) -> Path:
            # Native clips are always retained, in every output mode.
            self._finalize_combined_output(path, cleanup=False)
            self.combined_output = path
            self.stages["combined_video"] = "success"
            return path

        def failed(message: str) -> None:
            self.stages["combined_video"] = "failed"
            if not self.failure_message:
                self.failure_message = message
            self.status.emit(message)

        if not self._clips or (self._stop and not force):
            return None
        timestamp = getattr(self, "_run_timestamp", None) or time.strftime("%Y%m%d_%H%M%S")
        if len(self._clips) == 1:
            destination = self._available_path(
                self.output_dir / f"highlights_{timestamp}{self._clips[0].suffix.lower()}"
            )
            if destination.resolve() != self._clips[0].resolve():
                shutil.copy2(self._clips[0], destination)
            return succeeded(destination)

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            failed(
                "FFmpeg was not found; the Native clips were preserved and "
                "no Combined video was produced."
            )
            return None

        listing = self._available_path(self.output_dir / "ffmpeg_concat.txt")
        lines = []
        for clip in self._clips:
            # ffmpeg concat accepts forward slashes on Windows. Escape its
            # single-quoted path syntax rather than shell-quoting a command.
            normalized = str(clip.resolve()).replace("\\", "/").replace("'", r"'\''")
            lines.append(f"file '{normalized}'")
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")

        combined = self._available_path(self.output_dir / f"highlights_{timestamp}.mp4")
        copy_command = [
            ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
            "-c", "copy", str(combined),
        ]
        result = self._run_ffmpeg(copy_command, 900, interruptible=False)
        if self._stop and result is None:
            try:
                combined.unlink(missing_ok=True)
            except OSError:
                pass
            self.stages["combined_video"] = "failed"
            return None
        if result is not None and result.returncode == 0 and combined.exists():
            return succeeded(combined)

        self.status.emit("Stream-copy concatenation failed; retrying FFmpeg with re-encoding…")
        try:
            combined.unlink(missing_ok=True)
        except OSError:
            pass
        reencode_command = [
            ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
            "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(combined),
        ]
        result = self._run_ffmpeg(reencode_command, 1800, interruptible=False)
        if self._stop and result is None:
            try:
                combined.unlink(missing_ok=True)
            except OSError:
                pass
            self.stages["combined_video"] = "failed"
            return None
        if result is not None and result.returncode == 0 and combined.exists():
            return succeeded(combined)
        stderr = result.stderr[-600:] if result is not None and result.stderr else ""
        failed(
            "FFmpeg could not combine the Native clips; the Combined video was not "
            "produced. The Native clips were preserved. " + stderr
        )
        try:
            combined.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    def run(self) -> None:
        gateway: IRacingGateway | None = None
        # ``output_path`` is the preserved/presented path reported to the GUI.
        # Only ``self.final_output`` is ever an overlaid Final video.
        output_path: Path | None = None
        combined: Path | None = None
        failed = False
        error_emitted = False
        original_state = None
        saved_camera: dict[str, int | None] | None = None

        def report_failure(message: str) -> None:
            nonlocal failed, error_emitted
            failed = True
            if not self.failure_message:
                self.failure_message = message
            if not error_emitted:
                error_emitted = True
                self.error.emit(self.failure_message)

        def check_promised_stages(native_ok: bool) -> None:
            if not native_ok:
                report_failure(
                    "Not every selected Event produced a Native clip; "
                    "the Recording run is not a success."
                )
            elif combined is None or self.stages["combined_video"] != "success":
                report_failure(
                    self.failure_message
                    or "The Combined video was not produced; the Recording run is not a success."
                )
            elif (
                self.output_mode == "overlays"
                and self.stages["presentation"] != "success"
            ):
                report_failure(
                    self.failure_message
                    or "Overlay presentation failed; no Final video was created."
                )
            elif self.output_mode == "overlays" and self.final_output is None:
                report_failure(
                    self.failure_message
                    or "No Final video was created; the Recording run is not a success."
                )

        def finish_stopped_run(combined_path: Path | None) -> Path | None:
            """Give Stop safely one forced Overlay pass and report what exists."""

            self._post_combine(combined_path, force=True)
            if self.final_output is not None:
                self.status.emit(f"Final video created: {self.final_output}")
                return self.final_output
            if self.output_mode == "overlays":
                # _post_combine logs the detailed failure; make the missing
                # promised output explicit in the human-readable status log.
                self.status.emit(
                    "Overlay stage skipped or failed; no Final video was created. "
                    "The Combined video and Native clips were preserved."
                )
            if combined_path is not None:
                self.status.emit(f"Combined video created: {combined_path}")
                return combined_path
            self.status.emit(
                f"Recording stopped safely. Native clips were preserved in: {self.output_dir}"
            )
            return None

        try:
            # Sort only the run's selection: the review table and the Run
            # manifest keep their own discovery order. ``sorted`` is stable,
            # so Events sharing a replay position stay in discovery order.
            selected = sorted(
                (incident for incident in self.incidents if incident.include),
                key=replay_order_key,
            )
            if not selected:
                raise RuntimeError("No incidents are selected.")
            order = ", ".join(f"{self._event_frame(event):,}" for event in selected)
            self.status.emit(f"Recording selected Events in replay order: frame {order}.")
            for event in self.incidents:
                if not event.include:
                    self.status.emit(
                        f"Skipped Event (Include off): frame {self._event_frame(event)}, "
                        f"{event.kind}."
                    )
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self.video_dir.mkdir(parents=True, exist_ok=True)
            watchers = [(NativeVideoWatcher(self.video_dir), self.video_dir)]
            if self.fallback_video_dir:
                watchers.append(
                    (NativeVideoWatcher(self.fallback_video_dir), self.fallback_video_dir)
                )

            gateway = self.gateway_factory()
            gateway.connect()
            original_state = gateway.replay_state()
            if not original_state.has_replay:
                raise IRacingConnectionError(
                    "No replay is loaded. Launch the replay in iRacing and remain out of the car."
                )
            # Capture the camera before B-roll or any Event clip changes it so
            # the whole Recording run can put iRacing back as it found it.
            saved_camera = self._camera_snapshot(gateway)
            info = getattr(gateway, "track_info", None)
            if callable(info):
                try:
                    details = info()
                    if isinstance(details, dict):
                        self.track_name = str(details.get("track_name", ""))
                except Exception:
                    self.track_name = ""
            names = getattr(gateway, "driver_names", None)
            if callable(names):
                try:
                    fetched = names()
                    if isinstance(fetched, dict):
                        self._driver_names = fetched
                except Exception:
                    self._driver_names = {}
            self._standings_sampler = StandingsSampler() if (
                self.overlay_enabled and self.leaderboard_enabled
            ) else None

            # Real-time B-roll pass; failures are non-fatal and simply remove
            # the footage from the intro.
            self._record_broll(gateway, watchers)

            for index, incident in enumerate(selected, 1):
                if self._stop:
                    self.was_cancelled = True
                    break
                reusable = self._usable_native_clip(incident)
                if reusable is not None:
                    clip = reusable
                    incident.output_path = str(clip)
                    incident.metadata["native_clip_path"] = str(clip)
                    if not str(getattr(incident, "recording_status", "") or "").startswith("Recorded"):
                        incident.recording_status = "Recorded"
                    self.status.emit(
                        f"Clip {index}/{len(selected)}: reusing existing Native clip {clip.name}."
                    )
                else:
                    try:
                        clip = self._record_one(gateway, watchers, incident, index, len(selected))
                    except Exception:
                        incident.recording_status = "Failed"
                        self.event_done.emit(incident)
                        raise
                if clip:
                    self._clips.append(clip)
                    self._clip_sources.append((incident, clip))
                    incident.metadata["native_clip_path"] = str(clip)
                    # An explicit edit (including clearing the cell) wins over
                    # the camera/driver map; only untouched events are seeded.
                    if not incident.drivers_edited and not incident.driver_names:
                        seeded = []
                        for car_idx in (incident.car_idx, incident.car_idx_b):
                            if car_idx is None or car_idx < 0:
                                continue
                            name = self._driver_names.get(car_idx, "")
                            if name and name != "Unknown":
                                seeded.append(name)
                        incident.driver_names = seeded
                self.event_done.emit(incident)
                self.progress.emit(index, len(selected))

            # A run is only complete when every selected Event yielded a Native
            # clip. A partial set is never reported as a successful run.
            produced = {incident.event_id for incident, _clip in self._clip_sources}
            all_native_clips = all(incident.event_id in produced for incident in selected)
            self.stages["native_clips"] = "success" if all_native_clips else "failed"

            if self._stop:
                self.was_cancelled = True
                if self._clips:
                    self.status.emit(
                        "Recording stopped safely. Combining completed Native clips into a Combined video…"
                    )
                    combined = self._combine_clips(force=True)
                    output_path = finish_stopped_run(combined)
                else:
                    self.status.emit("Recording stopped safely. No Native clips were completed.")
            else:
                combined = self._combine_clips()
                if self._stop:
                    # Stop arrived after the combine but before presentation.
                    # A forced pass is the only path to a real Final video.
                    self.was_cancelled = True
                    self.status.emit(
                        "Recording stopped safely. Presenting the completed Native clips…"
                    )
                    output_path = finish_stopped_run(combined)
                else:
                    output_path = self._post_combine(combined)
                    if self._stop:
                        self.was_cancelled = True
                        # A stop during presentation is honoured once a real
                        # Final video exists; otherwise retry the forced pass.
                        if self.final_output is None:
                            output_path = finish_stopped_run(combined)
                        else:
                            output_path = self.final_output
                    else:
                        if output_path and self.output_mode == "native_only":
                            self.status.emit(
                                f"Native-only (diagnostic) run: the Combined video is at {output_path}."
                            )
                        elif output_path is None and self._clips:
                            self.status.emit(
                                f"Native clips were preserved in: {self.output_dir}; "
                                "no promised output was produced."
                            )
                        check_promised_stages(all_native_clips)

            # Stop safely is never a success, but a promised stage that failed
            # during the forced pass must still be reported as a failure.
            if self.was_cancelled and (
                self.stages["presentation"] == "failed"
                or self.stages["combined_video"] == "failed"
            ):
                check_promised_stages(True)
        except Exception as exc:
            if self.stages["native_clips"] == "unknown":
                self.stages["native_clips"] = "failed"
            report_failure(str(exc))
        finally:
            if gateway:
                # Each restoration step is independent: one rejected broadcast
                # must not stop the rest, and the log records every failure.
                try:
                    gateway.pause()
                except Exception as exc:
                    self.status.emit(f"Could not pause replay during cleanup: {exc}")
                if self._capture_active:
                    try:
                        gateway.end_video_capture()
                    except Exception as exc:
                        self.status.emit(f"Could not end native capture during cleanup: {exc}")
                    self._capture_active = False
                if original_state is not None:
                    try:
                        gateway.seek_absolute_frame(original_state.frame)
                        wait_for_frame(gateway, original_state.frame, timeout=3.0)
                    except Exception as exc:
                        self.status.emit(f"Could not restore replay position after the run: {exc}")
                    try:
                        if original_state.is_playing and not self._stop:
                            gateway.play()
                    except Exception as exc:
                        self.status.emit(f"Could not resume replay playback after the run: {exc}")
                if saved_camera is not None:
                    self._restore_camera(gateway, saved_camera, scope="after the run")
                try:
                    gateway.close()
                except Exception as exc:
                    self.status.emit(f"Could not close the iRacing connection after the run: {exc}")
            # A Stop safely request can arrive after the output branches have
            # run; it still decides the outcome and the emitted signal.
            if self._stop:
                self.was_cancelled = True
            if self.was_cancelled:
                for event in self.incidents:
                    if event.include and event.recording_status == "Pending":
                        event.recording_status = "Stopped"
                        self.event_done.emit(event)
            if failed:
                self.run_status = "failed"
            elif self.was_cancelled:
                self.run_status = "stopped"
            else:
                self.run_status = "success"
            try:
                self.output_dir.mkdir(parents=True, exist_ok=True)
                self._write_manifest(output_path)
            except Exception as exc:
                self.status.emit(f"Could not write Run manifest: {exc}")

            if self.was_cancelled:
                self.cancelled.emit(str(output_path or self.output_dir))
            elif not failed and not self._stop:
                self.done.emit(str(output_path or self.output_dir))
