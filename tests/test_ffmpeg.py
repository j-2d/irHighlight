import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core.ffmpeg import find_ffmpeg


class FindFFmpegTests(unittest.TestCase):
    def test_frozen_uses_ffmpeg_beside_executable_without_path_lookup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundled = root / "ffmpeg.exe"
            bundled.write_bytes(b"ffmpeg")

            with patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(root / "IRacingHighlightRecorder.exe")), \
                    patch.object(sys, "_MEIPASS", str(root / "_internal"), create=True), \
                    patch.object(shutil, "which", side_effect=AssertionError("PATH must not be used")):
                self.assertEqual(bundled.resolve(), Path(find_ffmpeg()).resolve())

    def test_frozen_uses_ffmpeg_from_bundle_dir(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle_dir = root / "_internal"
            bundle_dir.mkdir()
            bundled = bundle_dir / "ffmpeg.exe"
            bundled.write_bytes(b"ffmpeg")

            with patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(root / "IRacingHighlightRecorder.exe")), \
                    patch.object(sys, "_MEIPASS", str(bundle_dir), create=True), \
                    patch.object(shutil, "which", side_effect=AssertionError("PATH must not be used")):
                self.assertEqual(bundled.resolve(), Path(find_ffmpeg()).resolve())

    def test_frozen_without_bundled_ffmpeg_falls_back_to_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            on_path = str(root / "path" / "ffmpeg.exe")

            with patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(root / "IRacingHighlightRecorder.exe")), \
                    patch.object(sys, "_MEIPASS", None, create=True), \
                    patch.object(shutil, "which", return_value=on_path) as which:
                self.assertEqual(on_path, find_ffmpeg())
            which.assert_called_once_with("ffmpeg")

    def test_source_checkout_uses_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "ffmpeg.exe").write_bytes(b"bundled but ignored in source mode")
            on_path = str(root / "path" / "ffmpeg.exe")

            with patch.object(sys, "frozen", False, create=True), \
                    patch.object(sys, "executable", str(root / "python.exe")), \
                    patch.object(shutil, "which", return_value=on_path) as which:
                self.assertEqual(on_path, find_ffmpeg())
            which.assert_called_once_with("ffmpeg")


if __name__ == "__main__":
    unittest.main()
