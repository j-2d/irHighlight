import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core import settings as settings_module
from app.core.settings import AppSettings, SettingsStore


class SettingsStoreTests(unittest.TestCase):
    def test_round_trip_and_filter_merge(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict("os.environ", {
                "USERPROFILE": str(root / "profile"), "APPDATA": str(root)
            }):
                defaults = AppSettings()
                store = SettingsStore(root / "settings.json")
                settings = AppSettings(
                    pre_roll=4.5, filters={"spin": False, "race_start": False}
                )
                store.save(settings)

                loaded = store.load()

                expected = settings.to_dict()
                expected["filters"] = {**defaults.filters, **settings.filters}
                self.assertEqual(expected, loaded.to_dict())
                self.assertEqual(defaults.filters.keys(), loaded.filters.keys())
                self.assertEqual(4.5, loaded.pre_roll)
                self.assertEqual(defaults.post_roll, loaded.post_roll)
                self.assertEqual(defaults.output_dir, loaded.output_dir)
                self.assertEqual(defaults.video_dir, loaded.video_dir)
                self.assertFalse(loaded.filters["spin"])
                self.assertFalse(loaded.filters["race_start"])
                self.assertTrue(defaults.filters["replay_marker"])
                self.assertTrue(loaded.filters["replay_marker"])
                for field_name in (
                    "race_start_enabled",
                    "race_start_auto_detect",
                    "race_start_camera_group",
                    "race_start_camera_index",
                    "race_start_corner_mode",
                    "race_start_handoff",
                    "race_start_search_seconds",
                ):
                    self.assertEqual(
                        getattr(defaults, field_name), getattr(loaded, field_name)
                    )

    def test_corrupt_file_uses_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "settings.json"
            path.write_text("{not JSON", encoding="utf-8")
            with patch.dict("os.environ", {
                "USERPROFILE": str(root / "profile"), "APPDATA": str(root)
            }):
                loaded = SettingsStore(path).load()

                self.assertIsInstance(loaded, AppSettings)
                self.assertEqual(AppSettings().to_dict(), loaded.to_dict())

    def test_default_output_dir_uses_onedrive_videos(self):
        profile = Path("C:/Users/tester")
        with patch.dict("os.environ", {"USERPROFILE": str(profile)}):
            self.assertEqual(
                profile / "OneDrive" / "Videos" / "iRacing Highlights",
                settings_module.default_output_dir(),
            )

    def test_load_migrates_legacy_output_dir(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "Videos" / "iRacing Highlights"
            current = root / "OneDrive" / "Videos" / "iRacing Highlights"
            (root / "OneDrive" / "Videos").mkdir(parents=True)
            path = root / "settings.json"
            path.write_text(json.dumps({"output_dir": str(legacy)}), encoding="utf-8")
            with patch.object(settings_module, "default_output_dir", return_value=current), \
                    patch.object(settings_module, "legacy_output_dir", return_value=legacy), \
                    patch.dict("os.environ", {"USERPROFILE": str(root)}):
                loaded = SettingsStore(path).load()
        self.assertEqual(str(current), loaded.output_dir)

    def test_invalid_values_are_clamped_to_safe_defaults_or_ranges(self):
        settings = AppSettings.from_dict({
            "pre_roll": "not a number",
            "post_roll": 999,
            "camera_group": -5,
            "hint_playback_speed": 99,  # obsolete key from older settings files
            "auto_camera": "yes",
            "race_start_camera_group": 0,
            "race_start_corner_mode": "bad",
            "race_start_handoff": "bad",
            "race_start_search_seconds": 9999,
        })
        self.assertEqual(12.0, settings.pre_roll)
        self.assertEqual(90.0, settings.post_roll)
        self.assertEqual(1, settings.camera_group)
        self.assertTrue(settings.auto_camera)
        self.assertEqual(1, settings.race_start_camera_group)
        self.assertEqual("heuristic", settings.race_start_corner_mode)
        self.assertEqual("incident_auto_shot", settings.race_start_handoff)
        self.assertEqual(300.0, settings.race_start_search_seconds)
        self.assertFalse(hasattr(settings, "hint_playback_speed"))

        cases = [
            ({"pre_roll": -1}, "pre_roll", 0.0),
            ({"pre_roll": 100}, "pre_roll", 60.0),
            ({"pre_roll": "4.5"}, "pre_roll", 4.5),
            ({"pre_roll": None}, "pre_roll", 12.0),
            ({"post_roll": -3}, "post_roll", 0.0),
            ({"post_roll": 1_000}, "post_roll", 90.0),
            ({"post_roll": "not a number"}, "post_roll", 8.0),
            ({"camera_group": 0}, "camera_group", 1),
            ({"camera_group": 500}, "camera_group", 99),
            ({"camera_group": "not a number"}, "camera_group", 1),
            ({"camera_index": -2}, "camera_index", 0),
            ({"camera_index": 500}, "camera_index", 99),
            ({"camera_index": None}, "camera_index", 0),
            ({"race_start_enabled": False}, "race_start_enabled", False),
            ({"race_start_auto_detect": False}, "race_start_auto_detect", False),
            ({"race_start_camera_group": 0}, "race_start_camera_group", 1),
            ({"race_start_camera_group": 500}, "race_start_camera_group", 99),
            ({"race_start_camera_index": -2}, "race_start_camera_index", 0),
            ({"race_start_camera_index": 500}, "race_start_camera_index", 99),
            ({"race_start_corner_mode": "manual_frame"}, "race_start_corner_mode", "manual_frame"),
            ({"race_start_handoff": "none"}, "race_start_handoff", "none"),
            ({"race_start_search_seconds": 1}, "race_start_search_seconds", 10.0),
            ({"race_start_search_seconds": "bad"}, "race_start_search_seconds", 90.0),
        ]
        for payload, field_name, expected in cases:
            with self.subTest(payload=payload):
                parsed = AppSettings.from_dict(payload)
                self.assertEqual(expected, getattr(parsed, field_name))

    def test_legacy_video_folder_is_migrated_to_the_current_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "Documents" / "iRacing" / "videos"
            current = root / "OneDrive" / "Documents" / "iRacing" / "videos"
            legacy.mkdir(parents=True)
            current.mkdir(parents=True)
            with patch.object(settings_module, "default_video_dir", return_value=current), \
                    patch.object(settings_module, "legacy_video_dir", return_value=legacy), \
                    patch.object(settings_module, "_documents_dir", return_value=current.parent.parent):
                self.assertEqual(
                    str(current), settings_module.migrate_legacy_video_dir(str(legacy))
                )
                # A deliberately custom folder is never rewritten.
                self.assertEqual(
                    "D:\\custom\\videos",
                    settings_module.migrate_legacy_video_dir("D:\\custom\\videos"),
                )

    def test_load_migrates_a_saved_legacy_video_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "Documents" / "iRacing" / "videos"
            current = root / "OneDrive" / "Documents" / "iRacing" / "videos"
            current.mkdir(parents=True)
            path = root / "settings.json"
            path.write_text(json.dumps({"video_dir": str(legacy)}), encoding="utf-8")
            with patch.object(settings_module, "default_video_dir", return_value=current), \
                    patch.object(settings_module, "legacy_video_dir", return_value=legacy), \
                    patch.object(settings_module, "_documents_dir", return_value=current.parent.parent):
                loaded = SettingsStore(path).load()
        self.assertEqual(str(current), loaded.video_dir)

    def test_load_migrates_even_when_onedrive_videos_child_does_not_exist(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "Documents" / "iRacing" / "videos"
            current = root / "OneDrive" / "Documents" / "iRacing" / "videos"
            # Fresh install: OneDrive Documents exists, videos child does not.
            current.parent.parent.mkdir(parents=True)
            path = root / "settings.json"
            path.write_text(json.dumps({"video_dir": str(legacy)}), encoding="utf-8")
            with patch.object(settings_module, "default_video_dir", return_value=current), \
                    patch.object(settings_module, "legacy_video_dir", return_value=legacy), \
                    patch.object(settings_module, "_documents_dir", return_value=current.parent.parent):
                loaded = SettingsStore(path).load()
        self.assertEqual(str(current), loaded.video_dir)

if __name__ == "__main__":
    unittest.main()
