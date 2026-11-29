import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.core import overlay_renderer as renderer_module
from app.core.models import ClipOverlay, Incident, LeadChange, RenderPlan, StandingRow, StandingSnapshot
from app.core.overlay_renderer import (
    AssEvent,
    OverlayRenderer,
    RenderResult,
    VideoGeometry,
    ass_escape,
    ass_filter_path,
    ass_timestamp,
)


SETTINGS = SimpleNamespace(
    intro_seconds=2.0,
    leaderboard_rows=3,
    overlay_font_family="Arial",
    overlay_fonts_dir="C:/Fonts",
    overlay_time_offset=0.5,
    overlay_width=1280,
    overlay_height=720,
    overlay_fps=60,
)


class FakeFFmpeg:
    """Record commands and write a placeholder at the output path."""

    def __init__(
        self,
        *,
        fail_concat: bool = False,
        fail_copy_concat: bool = False,
        fail_encode: bool = False,
    ):
        self.commands: list[list[str]] = []
        self.fail_concat = fail_concat
        self.fail_copy_concat = fail_copy_concat
        self.fail_encode = fail_encode

    def __call__(self, command, timeout):
        self.commands.append(list(command))
        if "-filters" in command:
            return subprocess.CompletedProcess(command, 0, " ass\n scale\n", "")
        if "-version" in command:
            return subprocess.CompletedProcess(command, 0, "ffmpeg version 7.0-test", "")
        if "-i" in command and "-y" not in command:
            return subprocess.CompletedProcess(
                command, 1, "", "Stream #0:0: Video: wmv, 1280x720, 60 fps"
            )
        if "-f" in command and "concat" in command:
            copy = "-c" in command and command[command.index("-c") + 1] == "copy"
            if self.fail_concat or (self.fail_copy_concat and copy):
                return subprocess.CompletedProcess(command, 1, "", "concat failed")
        if self.fail_encode and "-vf" in command:
            return subprocess.CompletedProcess(command, 1, "", "encode failed")
        output = Path(command[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"rendered video")
        return subprocess.CompletedProcess(command, 0, "", "")


def make_renderer(
    root: Path,
    *,
    fail_concat: bool = False,
    fail_copy_concat: bool = False,
    fail_encode: bool = False,
):
    ffmpeg = FakeFFmpeg(
        fail_concat=fail_concat,
        fail_copy_concat=fail_copy_concat,
        fail_encode=fail_encode,
    )
    statuses: list[str] = []
    renderer = OverlayRenderer(root / "output", SETTINGS, statuses.append, ffmpeg)
    renderer.ffmpeg = "ffmpeg"
    return renderer, ffmpeg, statuses


def empty_events_clip(clip: Path) -> tuple[RenderPlan, Incident]:
    """A clip with no lower third, snapshots or lead changes (no ASS cues)."""

    overlay = ClipOverlay(
        clip_path=str(clip),
        start_frame=0,
        end_frame=300,
        intro_seconds=2.0,
        driver_names=[],
        lead_changes=[],
        standing_snapshots=[],
    )
    incident = Incident(
        time=0.0,
        kind="",
        severity="Official",
        description="no cues",
        frame=0,
        output_path=str(clip),
    )
    return (
        RenderPlan("Road America", "Summer Cup", None, clips=[overlay]),
        incident,
    )


def plan_with_clip(clip: Path) -> tuple[RenderPlan, Incident]:
    snapshot = StandingSnapshot(
        frame=0,
        replay_time=1.0,
        rows=[
            StandingRow(1, 1, "Alice"),
            StandingRow(2, 2, "Bob"),
        ],
    )
    change = LeadChange(
        frame=120,
        replay_time=3.0,
        new_leader_idx=2,
        previous_leader_idx=1,
        snapshot=StandingSnapshot(
            frame=120,
            replay_time=3.0,
            rows=[
                StandingRow(2, 1, "Bob"),
                StandingRow(1, 2, "Alice"),
            ],
        ),
    )
    overlay = ClipOverlay(
        clip_path=str(clip),
        start_frame=60,
        end_frame=360,
        intro_seconds=2.0,
        driver_names=["O'Neil {Fast}, \"Ace\"\nZoë"],
        lead_changes=[change],
        standing_snapshots=[snapshot],
    )
    incident = Incident(
        time=1.0,
        kind="Crash {big}",
        severity="Official",
        description="test",
        frame=120,
        overlay_title='Title, "quoted"',
        output_path=str(clip),
    )
    plan = RenderPlan(
        track_name="Road America - Full Course",
        event_name="Summer Cup",
        intro_path=None,
        clips=[overlay],
    )
    return plan, incident


class AssTests(unittest.TestCase):
    def test_escaping_preserves_quotes_and_escapes_ass_special_characters(self):
        escaped = ass_escape('O\'Neil {Fast}, "Ace"\nZoë\\N')
        self.assertIn("O'Neil", escaped)
        self.assertIn('"Ace"', escaped)
        self.assertIn("\\{Fast\\}", escaped)
        self.assertIn("\\,", escaped)
        self.assertIn("\\N", escaped)
        self.assertIn("Zoë", escaped)
        self.assertIn("\\\\N", escaped)

    def test_cue_time_and_filter_path_escaping(self):
        self.assertEqual("0:01:05.25", ass_timestamp(65.25))
        self.assertEqual("0:00:00.00", ass_timestamp(-1))
        self.assertTrue(ass_filter_path(Path("C:/clips/clip's.mp4")).startswith("ass="))
        self.assertIn("\\:", ass_filter_path(Path("C:/clips/clip.mp4")))

    def test_filter_path_escapes_commas_and_filtergraph_metacharacters(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "clips, [old]; new.ass"
            path.write_text("", encoding="utf-8")

            escaped = ass_filter_path(path)

            self.assertTrue(escaped.startswith("ass="))
            self.assertIn(r"\,", escaped)
            self.assertIn(r"\[", escaped)
            self.assertIn(r"\]", escaped)
            self.assertIn(r"\;", escaped)
            for index, character in enumerate(escaped[4:]):
                if character == ",":
                    self.assertEqual("\\", escaped[4 + index - 1])

    def test_style_block_survives_braces_in_font_family(self):
        geometry = VideoGeometry(1280, 720, 60)

        block = OverlayRenderer.style_block(geometry, "Font {Special}, Inc")

        self.assertIn("Style: LowerThird,", block)
        self.assertIn(r"\{Special\}", block)
        self.assertIn("44,&H00FFFFFF", block)

    def test_intro_cues_shift_by_broll_offset_and_clamp_to_intro(self):
        plan = RenderPlan("Road America", "Summer Cup", None)

        later = OverlayRenderer.intro_events(plan, 2.0, time_offset=0.5)
        earlier = OverlayRenderer.intro_events(plan, 2.0, time_offset=-0.5)
        beyond = OverlayRenderer.intro_events(plan, 2.0, time_offset=99.0)

        self.assertEqual((0.5, 2.0), (later[0].start, later[0].end))
        self.assertEqual((0.5, 2.0), (later[1].start, later[1].end))
        self.assertEqual((0.0, 1.5), (earlier[0].start, earlier[0].end))
        self.assertTrue(all(0.0 <= cue.start <= cue.end <= 2.0 for cue in beyond))

    def test_clip_cue_offset_shifts_lower_third_and_initial_board(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plan, incident = plan_with_clip(root / "clip.mp4")
            overlay = plan.clips[0]
            shifted = OverlayRenderer.clip_events(
                incident, overlay, lead_rows=3, time_offset=0.5
            )
            plain = OverlayRenderer.clip_events(
                incident, overlay, lead_rows=3, time_offset=0.0
            )
            duration = (overlay.end_frame - overlay.start_frame) / 60.0

            shifted_lower = next(cue for cue in shifted if cue.style == "LowerThird")
            shifted_board = next(
                cue for cue in shifted if cue.style == "Leaderboard"
            )
            plain_lower = next(cue for cue in plain if cue.style == "LowerThird")
            plain_board = next(cue for cue in plain if cue.style == "Leaderboard")

            self.assertAlmostEqual(0.8, shifted_lower.start)
            self.assertAlmostEqual(0.5, shifted_board.start)
            self.assertAlmostEqual(0.3, plain_lower.start)
            self.assertAlmostEqual(0.0, plain_board.start)
            # Every cue, including the lead-change flash, stays in the clip.
            self.assertTrue(
                all(0.0 <= cue.start <= cue.end <= duration for cue in shifted)
            )

    def test_clip_cues_use_frame_times_and_escaped_user_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, _statuses = make_renderer(root)
            plan, incident = plan_with_clip(root / "clip.mp4")
            events = OverlayRenderer.clip_events(
                incident, plan.clips[0], lead_rows=3, time_offset=0.5
            )
            ass_path = renderer.write_ass(
                root / "cues.ass", events, VideoGeometry(1280, 720, 60)
            )
            content = ass_path.read_text(encoding="utf-8")

            self.assertTrue(any("Dialogue:" in line for line in content.splitlines()))
            # Change at frame 120 with a 0.5 s correction is a 2.5 s cue.
            self.assertIn("0:00:02.50", content)
            self.assertIn("LEADERBOARD", content)
            self.assertIn('\\{Fast\\}', content)
            self.assertIn('"Ace"', content)
            self.assertIn("Zoë", content)
            self.assertIn("O'Neil", content)
            self.assertIn("Bob", content)

    def test_intro_events_use_event_then_track_name(self):
        plan = RenderPlan("Road America", "Summer Cup", None)
        events = OverlayRenderer.intro_events(plan, 2.0)
        self.assertEqual(["Summer Cup", "Road America"], [event.text for event in events])
        self.assertEqual("EventTitle", events[0].style)
        self.assertEqual("TrackName", events[1].style)


class RendererStageTests(unittest.TestCase):
    def test_intro_command_shape_and_font_arguments(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            broll = root / "output" / "broll_1.mp4"
            broll.write_bytes(b"broll")
            plan = RenderPlan("Road America", "Summer Cup", str(broll))

            intro = renderer.render_intro(plan, broll, VideoGeometry(1280, 720, 60))

            self.assertIsNotNone(intro)
            self.assertEqual("preroll.mp4", intro.name)
            command = ffmpeg.commands[-1]
            self.assertIn("-fontsdir", command)
            self.assertEqual("C:/Fonts", command[command.index("-fontsdir") + 1])
            vf = command[command.index("-vf") + 1]
            self.assertIn("ass=", vf)
            self.assertIn("1280:720", vf)
            self.assertIn("60", vf)
            self.assertIn(str(broll), command)
            self.assertTrue(any("intro" in line.lower() for line in statuses))
            ass_files = list((root / "output").glob("intro_*.ass"))
            self.assertEqual(1, len(ass_files))
            self.assertIn("Summer Cup", ass_files[0].read_text(encoding="utf-8"))

    def test_clip_command_burns_in_ass_and_reencodes_uniformly(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, _statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            plan, incident = plan_with_clip(clip)

            output = renderer.render_clip(plan.clips[0], incident, VideoGeometry(1280, 720, 60), 1)

            self.assertIsNotNone(output)
            command = ffmpeg.commands[-1]
            self.assertIn("-vf", command)
            self.assertIn("ass=", command[command.index("-vf") + 1])
            self.assertIn("libx264", command)
            self.assertIn("aac", command)
            self.assertIn("+faststart", command)
            ass_files = list((root / "output").glob("clip_*.ass"))
            self.assertEqual(1, len(ass_files))
            self.assertIn("LEAD CHANGE", ass_files[0].read_text(encoding="utf-8"))

    def test_no_ass_events_still_gets_uniform_encode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, _statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            plan, incident = empty_events_clip(clip)
            self.assertEqual([], OverlayRenderer.clip_events(incident, plan.clips[0], 3))

            output = renderer.render_clip(plan.clips[0], incident, VideoGeometry(1280, 720, 60), 1)

            self.assertIsNotNone(output)
            self.assertEqual("clip_001_overlay.mp4", output.name)
            self.assertTrue(output.exists())
            command = ffmpeg.commands[-1]
            vf = command[command.index("-vf") + 1]
            self.assertIn("fps=60", vf)
            self.assertIn("scale=1280:720", vf)
            self.assertIn("pad=1280:720", vf)
            self.assertNotIn("ass=", vf)
            self.assertIn("libx264", command)
            self.assertIn("aac", command)
            self.assertEqual([], list((root / "output").glob("clip_*.ass")))

    def test_failed_encode_reports_failure_without_a_final_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root, fail_encode=True)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = empty_events_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            self.assertTrue(result.failed_stages)
            self.assertIn("Overlay presentation failed", result.error)
            self.assertFalse((root / "output" / "highlights.mp4").exists())
            self.assertFalse((root / "output" / "highlights_overlay.mp4").exists())
            self.assertFalse((root / "output" / "clip_001_overlay.mp4").exists())
            self.assertEqual(b"native", clip.read_bytes())
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertFalse(raw.with_name(raw.stem + "_raw.mp4").exists())
            self.assertTrue(any("failed" in line.lower() for line in statuses))
            self.assertTrue(any(str(raw) in line for line in statuses))
            # No concat pass is attempted once a promised stage has failed.
            self.assertFalse(any("-f" in command and "concat" in command for command in ffmpeg.commands))

    def test_failed_per_clip_overlay_yields_no_final_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"), \
                    patch.object(OverlayRenderer, "render_clip", return_value=None):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            self.assertEqual([], result.rendered_clips)
            self.assertIn("clip_1", result.failed_stages)
            self.assertIn("Overlay presentation failed", result.error)
            self.assertFalse((root / "output" / "highlights.mp4").exists())
            self.assertEqual([], list((root / "output").glob("overlay_concat*.txt")))
            self.assertEqual(b"native", clip.read_bytes())
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertTrue(any("Combined video" in line for line in statuses))

    def test_intro_failure_prevents_a_final_video_when_intro_is_promised(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"), \
                    patch.object(OverlayRenderer, "render_intro", return_value=None):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertFalse(result.intro_ok)
            self.assertIn("intro", result.failed_stages)
            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            self.assertFalse((root / "output" / "highlights.mp4").exists())
            self.assertEqual(b"native", clip.read_bytes())
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertFalse(any("-f" in command and "concat" in command for command in ffmpeg.commands))
            self.assertTrue(any("Overlay presentation failed" in line for line in statuses))

    def test_zero_length_intro_is_not_a_promised_presentation_stage(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, _statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            renderer.settings.intro_seconds = 0.0
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"), \
                    patch.object(OverlayRenderer, "render_intro", return_value=None):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertTrue(result.final_ok)
            self.assertEqual([], result.failed_stages)
            self.assertTrue((root / "output" / "highlights.mp4").exists())

    def test_failed_stream_copy_retries_with_reencode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root, fail_copy_concat=True)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertTrue(result.final_ok)
            concats = [cmd for cmd in ffmpeg.commands if "-f" in cmd and "concat" in cmd]
            self.assertEqual(2, len(concats))
            self.assertEqual("copy", concats[0][concats[0].index("-c") + 1])
            self.assertEqual("libx264", concats[1][concats[1].index("-c:v") + 1])
            self.assertEqual("aac", concats[1][concats[1].index("-c:a") + 1])
            self.assertIn("+faststart", concats[1])
            self.assertTrue(any("re-encoding" in line.lower() for line in statuses))
            self.assertTrue((root / "output" / "highlights.mp4").exists())

    def test_failed_both_concat_attempts_leave_raw_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root, fail_concat=True)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            concats = [cmd for cmd in ffmpeg.commands if "-f" in cmd and "concat" in cmd]
            self.assertEqual(2, len(concats))
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertFalse((root / "output" / "highlights.mp4").exists())
            self.assertFalse((root / "output" / "highlights_overlay.mp4").exists())
            self.assertTrue(any("native clips were preserved" in line for line in statuses))

    def test_render_all_renames_raw_only_after_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(
                    plan, [incident], None, raw, sample_clip=clip
                )

            self.assertTrue(result.final_ok)
            self.assertEqual(str(root / "output" / "highlights.mp4"), result.output)
            self.assertTrue((root / "output" / "highlights.mp4").exists())
            self.assertTrue((root / "output" / "highlights_20261127_120000_raw.mp4").exists())
            self.assertFalse((root / "output" / "highlights_overlay.mp4").exists())
            concat = [cmd for cmd in ffmpeg.commands if "-f" in cmd and "concat" in cmd]
            self.assertEqual(1, len(concat))
            self.assertIn("-c", concat[0])
            self.assertEqual("copy", concat[0][concat[0].index("-c") + 1])
            self.assertTrue(any("Preserved the original" in line for line in statuses))

    def test_render_all_reports_the_exact_archived_combined_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, _statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            stale = root / "output" / "highlights_20261127_120000_raw.mp4"
            stale.write_bytes(b"older run")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(
                    plan, [incident], None, raw, sample_clip=clip
                )

            archived = root / "output" / "highlights_20261127_120000_raw_1.mp4"
            self.assertTrue(result.final_ok)
            self.assertTrue(archived.is_file())
            self.assertEqual(str(archived), result.combined_output)
            self.assertEqual(b"older run", stale.read_bytes())

    def test_failed_final_move_cleans_up_the_temporary_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)
            original_replace = Path.replace

            def fail_on_temporary(self, *args, **kwargs):
                if self.name == "highlights_overlay.mp4":
                    raise OSError("temporary is locked")
                return original_replace(self, *args, **kwargs)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"), \
                    patch.object(Path, "replace", fail_on_temporary):
                result = renderer.render_all(
                    plan, [incident], None, raw, sample_clip=clip
                )

            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            self.assertFalse((root / "output" / "highlights_overlay.mp4").exists())
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertTrue(any("Preserved the original" in line for line in statuses))

    def test_incident_matches_by_event_id_after_combine_rewrites_output_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, _statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)
            plan.clips[0].incident_event_id = incident.event_id
            # _combine_clips() rewrites output_path to the combined video.
            incident.output_path = str(raw)

            seen = []
            original = renderer.render_clip

            def capture(overlay, matched_incident, geometry, index):
                seen.append(matched_incident)
                return original(overlay, matched_incident, geometry, index)

            renderer.render_clip = capture
            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertTrue(result.final_ok)
            self.assertEqual([incident], seen)
            ass_files = sorted((root / "output").glob("clip_*.ass"))
            self.assertEqual(1, len(ass_files))
            content = ass_files[0].read_text(encoding="utf-8")
            self.assertIn("Crash", content)
            self.assertIn("quoted", content)

    def test_previous_highlights_is_preserved_as_highlights_raw(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            target = root / "output" / "highlights.mp4"
            target.write_bytes(b"previous final")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertTrue(result.final_ok)
            self.assertEqual(str(target), result.output)
            self.assertEqual(b"rendered video", target.read_bytes())
            self.assertEqual(
                b"previous final", (root / "output" / "highlights_raw.mp4").read_bytes()
            )
            self.assertEqual(
                b"raw combine",
                (root / "output" / "highlights_20261127_120000_raw.mp4").read_bytes(),
            )
            self.assertTrue(any("highlights_raw.mp4" in line for line in statuses))

    def test_failed_target_unlink_leaves_raw_untouched_and_reports_its_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            target = root / "output" / "highlights.mp4"
            target.write_bytes(b"previous final")
            plan, incident = plan_with_clip(clip)
            original_unlink = Path.unlink

            def fail_on_target(self, *args, **kwargs):
                if self == target:
                    raise OSError("target is locked")
                return original_unlink(self, *args, **kwargs)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"), \
                    patch.object(Path, "unlink", fail_on_target):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertEqual(b"previous final", target.read_bytes())
            self.assertFalse((root / "output" / "highlights_overlay.mp4").exists())
            self.assertTrue(any(str(raw) in line for line in statuses))

    def test_failed_final_render_preserves_raw_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, _ffmpeg, _statuses = make_renderer(root, fail_concat=True)
            (root / "output").mkdir(parents=True)
            clip = root / "output" / "clip.mp4"
            clip.write_bytes(b"native")
            raw = root / "output" / "highlights_20261127_120000.mp4"
            raw.write_bytes(b"raw combine")
            plan, incident = plan_with_clip(clip)

            with patch.object(renderer_module.shutil, "which", return_value="ffmpeg"):
                result = renderer.render_all(plan, [incident], None, raw, sample_clip=clip)

            self.assertFalse(result.final_ok)
            self.assertIsNone(result.output)
            self.assertEqual(b"raw combine", raw.read_bytes())
            self.assertFalse((root / "output" / "highlights.mp4").exists())
            self.assertFalse((root / "output" / "highlights_overlay.mp4").exists())

    def test_missing_ffmpeg_skips_overlays_without_touching_raw(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            renderer, ffmpeg, statuses = make_renderer(root)
            (root / "output").mkdir(parents=True)
            raw = root / "output" / "highlights.mp4"
            raw.write_bytes(b"raw")

            with patch.object(renderer_module.shutil, "which", return_value=None):
                result = renderer.render_all(RenderPlan("", "", None), [], None, raw)

            self.assertTrue(result.attempted)
            self.assertFalse(result.final_ok)
            self.assertEqual([], ffmpeg.commands)
            self.assertEqual(b"raw", raw.read_bytes())
            self.assertTrue(any("FFmpeg was not found" in line for line in statuses))

    def test_render_result_serializes_stage_flags(self):
        data = RenderResult(True, True, ["clip_001_overlay"], True, "highlights.mp4", "").to_dict()
        self.assertTrue(data["intro_ok"])
        self.assertTrue(data["final_ok"])
        self.assertEqual(["clip_001_overlay"], data["rendered_clips"])
        self.assertEqual([], data["failed_stages"])
        failed = RenderResult(True, error="bad encode", failed_stages=["clip_1"]).to_dict()
        self.assertFalse(failed["final_ok"])
        self.assertEqual(["clip_1"], failed["failed_stages"])


if __name__ == "__main__":
    unittest.main()
