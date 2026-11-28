import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BUILD_SCRIPT = Path(__file__).resolve().parents[1] / "packaging" / "build_exe.py"


def load_build_module():
    """Load the build driver as plain stdlib code, without running a build."""

    spec = importlib.util.spec_from_file_location("build_exe_under_test", BUILD_SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Could not load {BUILD_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BuildExeHelperTests(unittest.TestCase):
    def setUp(self):
        self.build_exe = load_build_module()

    def test_scoop_ffmpeg_target_expands_userprofile_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary)
            expected = profile / "apps" / "ffmpeg" / "current" / "bin" / "ffmpeg.exe"
            expected.parent.mkdir(parents=True)
            expected.write_bytes(b"ffmpeg")
            scoop_output = "~" + os.sep + os.path.join(
                "apps", "ffmpeg", "current", "bin", "ffmpeg.exe"
            )

            with patch.dict(os.environ, {"USERPROFILE": str(profile)}), \
                    patch.object(self.build_exe.shutil, "which", return_value="scoop.cmd"), \
                    patch.object(self.build_exe.subprocess, "run",
                                 return_value=SimpleNamespace(
                                     returncode=0, stdout=scoop_output + "\n", stderr=""
                                 )):
                target = self.build_exe.scoop_ffmpeg_target()

            self.assertEqual(expected.resolve(), target.resolve())

    def test_resolve_ffmpeg_accepts_explicit_real_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            ffmpeg = Path(temporary) / "bin" / "ffmpeg.exe"
            ffmpeg.parent.mkdir(parents=True)
            ffmpeg.write_bytes(b"ffmpeg")

            with patch.object(
                self.build_exe.shutil, "which",
                side_effect=AssertionError("PATH must not be used for an explicit path"),
            ):
                resolved = self.build_exe.resolve_ffmpeg(str(ffmpeg))

            self.assertEqual(ffmpeg.resolve(), resolved)

    def test_resolve_ffmpeg_rejects_unresolved_scoop_shim(self):
        with tempfile.TemporaryDirectory() as temporary:
            shim = Path(temporary) / "scoop" / "shims" / "ffmpeg.exe"
            shim.parent.mkdir(parents=True)
            shim.write_bytes(b"shim")

            with patch.object(self.build_exe, "scoop_ffmpeg_target", return_value=None), \
                    self.assertRaisesRegex(
                        self.build_exe.BuildError, "Could not resolve the Scoop shim"
                    ):
                self.build_exe.resolve_ffmpeg(str(shim))

    def test_is_scoop_shim_detects_sibling_shim_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            ffmpeg = Path(temporary) / "ffmpeg.exe"
            ffmpeg.write_bytes(b"ffmpeg")
            self.assertFalse(self.build_exe.is_scoop_shim(ffmpeg))

            ffmpeg.with_suffix(".shim").write_text("pointer", encoding="utf-8")
            self.assertTrue(self.build_exe.is_scoop_shim(ffmpeg))


if __name__ == "__main__":
    unittest.main()
