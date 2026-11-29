from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .ffmpeg import find_ffmpeg
from .models import ClipOverlay, Incident, RenderPlan, StandingSnapshot

RunFFmpeg = Callable[[list[str], float], subprocess.CompletedProcess | None]


def ass_escape(text: Any) -> str:
    """Escape text for an ASS dialogue field.

    User text is always written to a UTF-8 subtitle file, never interpolated
    into a shell command.
    """

    value = str(text if text is not None else "")
    value = value.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")
    return value.replace(",", "\\,")


def ass_timestamp(seconds: float) -> str:
    """Format seconds as an ASS H:MM:SS.cc cue time."""

    total = max(0.0, float(seconds))
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    secs = total % 60
    return f"{hours}:{minutes:02d}:{secs:05.2f}"


def ass_filter_path(path: Path) -> str:
    """Escape a Windows path for FFmpeg's ``ass`` filter argument.

    The filtergraph parser treats commas (and brackets/semicolons) as filter
    separators, so an unescaped comma in a folder name would split this filter
    and disable the burned-in subtitles.
    """

    normalized = str(Path(path).resolve()).replace("\\", "/")
    escaped = normalized
    for character in ("\\", "'", ":", ",", "[", "]", ";"):
        escaped = escaped.replace(character, "\\" + character)
    return "ass=" + escaped


def _shift_time(value: float, offset: float, limit: float) -> float:
    """Clamp a time shifted by ``offset`` into ``[0, limit]``."""

    return min(limit, max(0.0, float(value) + float(offset)))


def _shift_window(start: float, end: float, offset: float, limit: float) -> tuple[float, float]:
    """Shift a cue window, keeping a short visible cue when clamped at an edge."""

    limit = max(0.0, float(limit))
    shifted_start = _shift_time(start, offset, limit)
    shifted_end = _shift_time(end, offset, limit)
    if shifted_end <= shifted_start:
        if shifted_start >= limit:
            shifted_start = max(0.0, limit - min(0.1, limit))
            shifted_end = limit
        else:
            shifted_end = min(limit, shifted_start + min(0.1, limit))
    return shifted_start, shifted_end


@dataclass
class AssEvent:
    start: float
    end: float
    text: str
    style: str = "Default"
    layer: int = 0


@dataclass
class VideoGeometry:
    width: int
    height: int
    fps: float

    @property
    def valid(self) -> bool:
        return self.width >= 16 and self.height >= 16 and self.fps > 0

    @property
    def scale_filters(self) -> str:
        return (
            f"scale={self.width}:{self.height}:force_original_aspect_ratio=decrease,"
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2"
        )


@dataclass
class RenderResult:
    attempted: bool = False
    intro_ok: bool = False
    rendered_clips: list[str] = field(default_factory=list)
    final_ok: bool = False
    output: str | None = None
    # Exact archived Combined-video path after the renderer renamed it. The
    # recorder uses this instead of guessing which _raw archive is current.
    combined_output: str | None = None
    error: str = ""
    # Names of presentation stages that were promised but did not succeed.
    # A nonempty list always prevents a Final video from being rendered.
    failed_stages: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "intro_ok": self.intro_ok,
            "rendered_clips": list(self.rendered_clips),
            "final_ok": self.final_ok,
            "output": self.output,
            "combined_output": self.combined_output,
            "error": self.error,
            "failed_stages": list(self.failed_stages),
        }


class OverlayRenderer:
    """Render ASS subtitles onto native clips with FFmpeg only.

    Every FFmpeg invocation is delegated to ``run_ffmpeg`` (the recorder's
    ``_run_ffmpeg``), so cancellation and timeouts stay in one place. Render
    calls intentionally use the default non-interruptible behaviour, matching
    the existing final combine.
    """

    def __init__(
        self,
        output_dir: Path | str,
        settings: Any,
        status: Callable[[str], None],
        run_ffmpeg: RunFFmpeg,
        *,
        probe: Callable[..., subprocess.CompletedProcess] | None = None,
    ):
        self.output_dir = Path(output_dir)
        self.settings = settings
        self.status = status
        self.run_ffmpeg = run_ffmpeg
        self.probe = probe or subprocess.run
        self.ffmpeg: str | None = None
        self.ffmpeg_version = ""
        self.last_combined_output: Path | None = None

    def _log(self, message: str) -> None:
        self.status(message)

    @staticmethod
    def style_block(geometry: VideoGeometry, font_family: str) -> str:
        # Build the style line directly: an ASS-escaped user font can contain
        # braces, and feeding it through str.format() would raise KeyError.
        font = ass_escape(font_family or "Arial")
        styles = [
            ("EventTitle", 44, "&H00FFFFFF", 5, 40, 40, 40),
            ("TrackName", 26, "&H00D8E8FF", 5, 40, 40, 90),
            ("LowerThird", 22, "&H00FFFFFF", 1, 40, 40, 40),
            ("Leaderboard", 18, "&H00FFFFFF", 9, 30, 30, 30),
            ("LeadChange", 22, "&H0000FFC0", 9, 30, 30, 30),
        ]
        lines = []
        for name, size, colour, alignment, margin_l, margin_r, margin_v in styles:
            prefix = (
                f"{font},{size},{colour},&H000000FF,&H00000000,&H80000000,0,0,0,0,"
                "100,100,0,0,3,2,1,"
            )
            lines.append(
                f"Style: {name},{prefix}{alignment},{margin_l},{margin_r},{margin_v},1"
            )
        return (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            f"PlayResX: {geometry.width}\n"
            f"PlayResY: {geometry.height}\n"
            "WrapStyle: 2\n"
            "ScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
            "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding\n"
            + "\n".join(lines)
            + "\n\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )

    def write_ass(self, path: Path, events: list[AssEvent], geometry: VideoGeometry) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        header = self.style_block(geometry, str(getattr(self.settings, "overlay_font_family", "Arial")))
        lines = [header]
        for event in events:
            lines.append(
                f"Dialogue: {int(event.layer)},{ass_timestamp(event.start)},"
                f"{ass_timestamp(event.end)},{event.style},,0,0,0,,{ass_escape(event.text)}\n"
            )
        path.write_text("".join(lines), encoding="utf-8")
        return path

    @staticmethod
    def intro_events(
        plan: RenderPlan, intro_seconds: float, time_offset: float = 0.0
    ) -> list[AssEvent]:
        title = (plan.event_name or plan.track_name).strip()
        track = (plan.track_name or "").strip()
        duration = max(0.1, float(intro_seconds))
        start, end = _shift_window(0.0, duration, time_offset, duration)
        events: list[AssEvent] = []
        if title:
            events.append(AssEvent(start, end, title, "EventTitle"))
        if track and track != title:
            events.append(AssEvent(start, end, track, "TrackName"))
        return events

    @staticmethod
    def clip_events(
        incident: Incident,
        overlay: ClipOverlay,
        lead_rows: int = 5,
        time_offset: float = 0.0,
    ) -> list[AssEvent]:
        """Build lower-third and leaderboard cues for one incident clip.

        ``time_offset`` shifts every cue (lower-third, initial board, lead
        changes), with all times clamped inside the clip duration.
        """

        events: list[AssEvent] = []
        duration = max(0.2, (overlay.end_frame - overlay.start_frame) / 60.0)
        offset = float(time_offset)
        names = [name.strip() for name in overlay.driver_names if name and name.strip()]
        title = (incident.overlay_title or "").strip()
        parts = [part for part in (incident.kind.strip(), title, ", ".join(names)) if part]
        lower_third = " — ".join(parts)
        if lower_third:
            start, end = _shift_window(0.3, min(duration, 4.3), offset, duration)
            events.append(AssEvent(start, end, lower_third, "LowerThird"))

        rows_limit = max(1, int(lead_rows))
        snapshots = [
            snap for snap in overlay.standing_snapshots if snap and snap.rows
        ]
        if not snapshots:
            return events
        snapshots.sort(key=lambda snap: snap.frame)
        changes = sorted(overlay.lead_changes, key=lambda change: change.frame)

        # Shift each lead-change boundary once; all cues below reuse them.
        boundaries: list[float] = []
        previous = 0.0
        for change in changes:
            boundary = max(previous, _shift_time(change.frame / 60.0, offset, duration))
            boundaries.append(boundary)
            previous = boundary
        boundaries.append(duration)

        initial = snapshots[0]
        if changes:
            board_start, board_end = _shift_window(
                _shift_time(0.0, offset, duration), boundaries[0], 0.0, duration
            )
        else:
            board_start, board_end = _shift_window(0.0, duration, offset, duration)
        events.append(
            AssEvent(board_start, board_end, OverlayRenderer._board_text(initial, rows_limit), "Leaderboard")
        )
        for index, change in enumerate(changes):
            start = boundaries[index]
            end = boundaries[index + 1]
            snapshot = change.snapshot or (
                snapshots[index + 1] if index + 1 < len(snapshots) else initial
            )
            if start < end:
                events.append(
                    AssEvent(start, end, OverlayRenderer._board_text(snapshot, rows_limit), "Leaderboard")
                )
            name = ""
            for row in snapshot.rows:
                if row.car_idx == change.new_leader_idx:
                    name = row.driver_name
                    break
            lead_start, lead_end = _shift_window(start, start + 2.0, 0.0, duration)
            events.append(
                AssEvent(lead_start, lead_end, f"LEAD CHANGE: {name}".rstrip(), "LeadChange")
            )
        return events

    @staticmethod
    def _board_text(snapshot: StandingSnapshot, rows_limit: int) -> str:
        lines = ["LEADERBOARD"]
        for row in snapshot.rows[:rows_limit]:
            lines.append(f"{row.position}. {row.driver_name}")
        return "\n".join(lines)

    def _output_path(self, stem: str, suffix: str = ".mp4") -> Path:
        desired = self.output_dir / f"{stem}{suffix}"
        if not desired.exists():
            return desired
        index = 1
        while True:
            candidate = desired.with_name(f"{stem}_{index}{suffix}")
            if not candidate.exists():
                return candidate
            index += 1

    def _probe_geometry(self, clip: Path | None, ffmpeg: str) -> VideoGeometry | None:
        if clip is not None and clip.exists() and shutil.which("ffprobe"):
            try:
                result = self.probe(
                    [
                        "ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height,r_frame_rate",
                        "-of", "default=nw=1", str(clip),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                output = (result.stdout or "") + (result.stderr or "")
                width = int(re.search(r"width=(\d+)", output).group(1)) if re.search(r"width=(\d+)", output) else 0
                height = int(re.search(r"height=(\d+)", output).group(1)) if re.search(r"height=(\d+)", output) else 0
                rate = re.search(r"r_frame_rate=(\d+)/(\d+)", output)
                fps = float(rate.group(1)) / max(1, float(rate.group(2))) if rate else 0.0
                geometry = VideoGeometry(width, height, fps)
                if geometry.valid:
                    return geometry
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
                pass
        if clip is not None and clip.exists():
            try:
                result = self.run_ffmpeg([ffmpeg, "-hide_banner", "-i", str(clip)], 30)
                stderr = (result.stderr or "") if result is not None else ""
                dimensions = re.search(r"(\d{2,5})x(\d{2,5})", stderr)
                rate = re.search(r"(\d+(?:\.\d+)?)\s*fps", stderr)
                geometry = VideoGeometry(
                    int(dimensions.group(1)) if dimensions else 0,
                    int(dimensions.group(2)) if dimensions else 0,
                    float(rate.group(1)) if rate else 0.0,
                )
                if geometry.valid:
                    return geometry
            except Exception:
                pass
        geometry = VideoGeometry(
            int(getattr(self.settings, "overlay_width", 0) or 0),
            int(getattr(self.settings, "overlay_height", 0) or 0),
            float(getattr(self.settings, "overlay_fps", 0) or 0),
        )
        return geometry if geometry.valid else None

    def preflight(self, clip: Path | None = None) -> VideoGeometry | None:
        """Check FFmpeg/libass and resolve the output geometry."""

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self._log("FFmpeg was not found; preserving the native clips and manifest.")
            return None
        self.ffmpeg = ffmpeg
        try:
            version = self.run_ffmpeg([ffmpeg, "-hide_banner", "-version"], 30)
            first_line = (version.stdout or version.stderr or "").splitlines() if version else []
            self.ffmpeg_version = first_line[0] if first_line else ""
        except Exception:
            self.ffmpeg_version = ""
        try:
            filters = self.run_ffmpeg([ffmpeg, "-hide_banner", "-filters"], 30)
            available = ((filters.stdout or "") + (filters.stderr or "")) if filters else ""
            if not re.search(r"\bass\b", available, re.IGNORECASE):
                self._log("FFmpeg has no ass filter (libass); preserving the native clips.")
                return None
        except Exception as exc:
            self._log(f"Could not check FFmpeg filters ({exc}); preserving the native clips.")
            return None
        geometry = self._probe_geometry(clip, ffmpeg)
        if geometry is None:
            self._log("Could not determine clip geometry; preserving the native clips.")
        return geometry

    def _base_command(self) -> list[str]:
        assert self.ffmpeg is not None
        command = [self.ffmpeg, "-y"]
        fonts_dir = str(getattr(self.settings, "overlay_fonts_dir", "") or "").strip()
        if fonts_dir:
            command += ["-fontsdir", fonts_dir]
        return command

    def render_intro(
        self, plan: RenderPlan, broll_path: Path | None, geometry: VideoGeometry
    ) -> Path | None:
        intro_seconds = max(0.0, float(getattr(self.settings, "intro_seconds", 5.0)))
        if intro_seconds <= 0:
            return None
        ass_path = self._output_path(f"intro_{time.strftime('%Y%m%d_%H%M%S')}", ".ass")
        self.write_ass(
            ass_path,
            self.intro_events(
                plan,
                intro_seconds,
                time_offset=float(getattr(self.settings, "broll_time_offset", 0.0) or 0.0),
            ),
            geometry,
        )
        command = self._base_command()
        if broll_path is not None and broll_path.exists():
            command += ["-i", str(broll_path), "-t", f"{intro_seconds:.3f}"]
        else:
            colour = "color=c=0x101820:s=%dx%d:r=%g" % (geometry.width, geometry.height, geometry.fps)
            command += ["-f", "lavfi", "-i", colour, "-t", f"{intro_seconds:.3f}"]
        filters = (
            f"fps={geometry.fps:g},{geometry.scale_filters},{ass_filter_path(ass_path)}"
        )
        command += [
            "-vf", filters, "-c:v", "libx264", "-c:a", "aac",
            "-movflags", "+faststart", str(self.output_dir / "preroll.mp4"),
        ]
        self._log("Rendering the Intro title sequence…")
        result = self.run_ffmpeg(command, 900)
        if result is not None and result.returncode == 0 and (self.output_dir / "preroll.mp4").exists():
            return self.output_dir / "preroll.mp4"
        self._log("Intro rendering failed; a Final video cannot be produced.")
        return None

    def render_clip(
        self, overlay: ClipOverlay, incident: Incident, geometry: VideoGeometry, index: int
    ) -> Path | None:
        source = Path(overlay.clip_path)
        if not source.exists():
            return None
        events = self.clip_events(
            incident,
            overlay,
            lead_rows=int(getattr(self.settings, "leaderboard_rows", 5)),
            time_offset=float(getattr(self.settings, "overlay_time_offset", 0.0) or 0.0),
        )
        ass_path: Path | None = None
        if events:
            ass_path = self._output_path(
                f"clip_{index:03d}_{time.strftime('%Y%m%d_%H%M%S')}", ".ass"
            )
            self.write_ass(ass_path, events, geometry)

        # Always run the same encode pass, even with no ASS cues, so every
        # clip has uniform fps/geometry/codecs for the concat demuxer.
        filters = f"fps={geometry.fps:g},{geometry.scale_filters}"
        if ass_path is not None:
            filters += f",{ass_filter_path(ass_path)}"
        destination = self._output_path(f"clip_{index:03d}_overlay")
        command = self._base_command() + ["-i", str(source)]
        command += [
            "-vf", filters,
            "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(destination),
        ]
        label = "overlay" if ass_path is not None else "uniform encode"
        self._log(f"Rendering {label} for clip {index}…")
        result = self.run_ffmpeg(command, 900)
        if result is not None and result.returncode == 0 and destination.exists():
            return destination
        self._log(f"Clip {index} {label} failed; the Native clip was preserved.")
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        # The strict contract has no honest-degradation path: an Overlays
        # failure must never be presented as a Final video. render_all() marks
        # the stage failed and leaves the Native clips and Combined video intact.
        return None

    def render_final(
        self, intro: Path | None, rendered: list[Path], raw_output: Path | None
    ) -> Path | None:
        if not rendered:
            return None
        self.last_combined_output = raw_output
        combined_label = (
            str(raw_output) if raw_output is not None else "(no Combined video path recorded)"
        )
        listing = self._output_path("overlay_concat", ".txt")
        clips = ([intro] if intro is not None and intro.exists() else []) + rendered
        lines = [
            "file '" + str(path.resolve()).replace("\\", "/").replace("'", r"'\''") + "'"
            for path in clips
        ]
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary = self.output_dir / "highlights_overlay.mp4"
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        command = self._base_command() + [
            "-f", "concat", "-safe", "0", "-i", str(listing),
            "-c", "copy", str(temporary),
        ]
        self._log("Combining the overlaid clips…")
        result = self.run_ffmpeg(command, 900)
        succeeded = result is not None and result.returncode == 0 and temporary.exists()
        if not succeeded:
            # Mixed native/overlaid clips (or an audio/codec mismatch) can
            # defeat the concat demuxer's stream copy. Mirror the recorder's
            # combine fallback and re-encode the whole list.
            self._log("Stream-copy concatenation failed; retrying FFmpeg with re-encoding…")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            reencode_command = self._base_command() + [
                "-f", "concat", "-safe", "0", "-i", str(listing),
                "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(temporary),
            ]
            result = self.run_ffmpeg(reencode_command, 1800)
            succeeded = result is not None and result.returncode == 0 and temporary.exists()
        if not succeeded:
            self._log(
                "Overlay presentation failed; no Final video was created. "
                f"The native clips were preserved and the Combined video remains at {combined_label}."
            )
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return None

        target = self.output_dir / "highlights.mp4"

        def preserved_path() -> Path:
            # The manifest still points at the raw combine while finalization
            # is in progress; always say where that video actually is.
            if raw_output is not None and raw_output.exists():
                return raw_output
            return target

        def cleanup_temporary() -> None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

        # A pre-existing highlights.mp4 belongs to an earlier run. Copy (not
        # move) it aside so no later failure can lose either video.
        if target.exists() and (raw_output is None or target.resolve() != raw_output.resolve()):
            previous = self._output_path("highlights_raw", target.suffix)
            try:
                shutil.copy2(target, previous)
                self._log(f"Preserved the previous Final video as {previous.name}.")
            except OSError as exc:
                self._log(f"Could not preserve the previous Final video: {exc}")
                self._log(f"Preserved the original Combined video at {preserved_path()}.")
                cleanup_temporary()
                return None
        # Remove the old target and put the rendered video in place before
        # touching the raw combine. If either step fails, the raw combine is
        # still at the path recorded in the manifest.
        try:
            if target.exists():
                target.unlink()
        except OSError as exc:
            self._log(f"Could not replace the previous Final video: {exc}")
            self._log(f"Preserved the original Combined video at {preserved_path()}.")
            cleanup_temporary()
            return None
        try:
            temporary.replace(target)
        except OSError as exc:
            self._log(f"Could not move the rendered video into place: {exc}")
            self._log(f"Preserved the original Combined video at {preserved_path()}.")
            cleanup_temporary()
            return None
        # Only now that highlights.mp4 is complete, rename the timestamped raw
        # combine to keep its own _raw copy for this run.
        if (
            raw_output is not None
            and raw_output.exists()
            and raw_output.resolve() != target.resolve()
        ):
            renamed = self._output_path(raw_output.stem + "_raw", raw_output.suffix)
            try:
                raw_output.replace(renamed)
                self.last_combined_output = renamed
                self._log(f"Preserved the original Combined video as {renamed.name}.")
            except OSError as exc:
                self._log(f"Could not rename the original Combined video: {exc}")
        return target

    @staticmethod
    def _incident_for_clip(clip: ClipOverlay, incidents: list[Incident]) -> Incident | None:
        """Find the incident behind a clip even after combine rewrote its path."""

        if clip.incident_event_id:
            for incident in incidents:
                if incident.event_id == clip.incident_event_id:
                    return incident
        # Older plans have no stable id; keep the original path lookup.
        for incident in incidents:
            if incident.output_path == clip.clip_path:
                return incident
        return None

    def render_all(
        self,
        plan: RenderPlan,
        incidents: list[Incident],
        broll_path: Path | None,
        raw_output: Path | None,
        sample_clip: Path | None = None,
    ) -> RenderResult:
        result = RenderResult(attempted=True)
        combined_label = (
            str(raw_output) if raw_output is not None else "(no Combined video path recorded)"
        )

        def report_presentation_failure() -> None:
            result.error = (
                "Overlay presentation failed; no Final video was created. "
                f"The Combined video and Native clips were preserved at {combined_label}."
            )
            self._log(result.error)

        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            geometry = self.preflight(sample_clip or raw_output)
            if geometry is None:
                result.failed_stages.append("preflight")
                result.error = "FFmpeg/libass or geometry was unavailable."
                self._log(
                    "Overlay presentation failed; no Final video was created. "
                    f"The Combined video and Native clips were preserved at {combined_label}."
                )
                return result

            # An Intro is only promised when the configured length is positive.
            intro_promised = float(getattr(self.settings, "intro_seconds", 5.0) or 0.0) > 0.0
            intro = self.render_intro(plan, broll_path, geometry)
            result.intro_ok = intro is not None
            if intro_promised and intro is None:
                result.failed_stages.append("intro")

            rendered: list[Path] = []
            for index, clip in enumerate(plan.clips, 1):
                incident = self._incident_for_clip(clip, incidents)
                output = self.render_clip(clip, incident or Incident(
                    time=0.0, kind="", description=""
                ), geometry, index)
                if output is None:
                    # No honest degradation: an unoverlaid Native clip is never
                    # folded into the Final video.
                    result.failed_stages.append(f"clip_{index}")
                    self._log(
                        f"Clip {index} Overlays failed; no Final video will be rendered. "
                        f"The Native clip and Combined video remain at {combined_label}."
                    )
                    continue
                rendered.append(output)
                result.rendered_clips.append(str(output))

            if result.failed_stages:
                report_presentation_failure()
                return result

            # Every promised presentation stage succeeded, so it is safe to
            # write a Final video. render_final leaves the Combined video and
            # Native clips untouched if this last stage fails.
            path = self.render_final(intro, rendered, raw_output)
            result.output = str(path) if path is not None else None
            archived = self.last_combined_output or raw_output
            result.combined_output = str(archived) if archived is not None else None
            result.final_ok = result.output is not None
            if not result.final_ok:
                result.failed_stages.append("final")
                report_presentation_failure()
        except Exception as exc:
            result.failed_stages.append("presentation")
            result.error = str(exc)
            self._log(f"Overlay presentation failed: {exc}")
        return result
