import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ScreenshotCaptureTests(unittest.TestCase):
    def test_capture_helper_avoids_the_offscreen_platform(self):
        if sys.platform != "win32":
            self.skipTest("native Qt platform check is Windows-only")
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "docs" / "media" / "capture_widget.py"),
                "--print-platform",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        platform = result.stdout.strip().splitlines()[-1]
        self.assertNotEqual(
            platform,
            "offscreen",
            "PR screenshots must use the native platform so text renders",
        )

    def test_verification_helper_is_available_and_parses(self):
        script = ROOT / "docs" / "media" / "verify_screenshot_text.ps1"
        self.assertTrue(script.is_file())
        if sys.platform != "win32":
            self.skipTest("PowerShell parser check is Windows-only")
        command = (
            "$tokens = $null; $errors = $null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{script}', "
            "[ref]$tokens, [ref]$errors) | Out-Null; "
            "if ($errors.Count) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_pr_docs_warn_about_offscreen_captures(self):
        for relative_path in (
            "AGENTS.md",
            "README.md",
            ".github/pull_request_template.md",
        ):
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8").casefold()
                self.assertIn("offscreen", text)
                self.assertIn("verify_screenshot_text", text)


if __name__ == "__main__":
    unittest.main()
