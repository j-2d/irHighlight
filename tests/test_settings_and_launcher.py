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
                    pre_roll=4.5,
                    camera_group_name="TV1",
                    filters={"spin": False, "race_start": False},
                    candidate_thresholds={
                        "player_incident": 2,
                        "offtrack": 3,
                        "spin": 2.25,
                        "near_miss": 0.0002,
                    },
                )
                store.save(settings)

                saved = json.loads((root / "settings.json").read_text(encoding="utf-8"))
                self.assertNotIn("crash", saved["filters"])
                self.assertNotIn("crash", saved["candidate_thresholds"])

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
                self.assertEqual(
                    settings.candidate_thresholds, loaded.candidate_thresholds
                )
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

    def test_overlay_settings_round_trip(self):
        settings = AppSettings(
            event_name="Season 4 Final",
            overlay_enabled=False,
            intro_seconds=6.5,
            broll_enabled=True,
            broll_camera_group=2,
            broll_camera_index=4,
            broll_start_frame=300,
            broll_seconds=7.5,
            broll_time_offset=-0.75,
            leaderboard_enabled=False,
            leaderboard_rows=10,
            overlay_font_family="Consolas",
            overlay_fonts_dir="C:/Windows/Fonts",
            overlay_time_offset=1.25,
            overlay_width=1280,
            overlay_height=720,
            overlay_fps=30,
        )
        with tempfile.TemporaryDirectory() as temporary:
            store = SettingsStore(Path(temporary) / "settings.json")
            store.save(settings)
            loaded = store.load()

        for name in (
            "event_name",
            "overlay_enabled",
            "intro_seconds",
            "broll_enabled",
            "broll_camera_group",
            "broll_camera_index",
            "broll_start_frame",
            "broll_seconds",
            "broll_time_offset",
            "leaderboard_enabled",
            "leaderboard_rows",
            "overlay_font_family",
            "overlay_fonts_dir",
            "overlay_time_offset",
            "overlay_width",
            "overlay_height",
            "overlay_fps",
        ):
            with self.subTest(setting=name):
                self.assertEqual(getattr(settings, name), getattr(loaded, name))

    def test_empty_settings_json_loads_every_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "settings.json"
            path.write_text("{}", encoding="utf-8")
            with patch.dict("os.environ", {
                "USERPROFILE": str(root / "profile"), "APPDATA": str(root)
            }):
                loaded = SettingsStore(path).load()

                self.assertEqual(AppSettings().to_dict(), loaded.to_dict())

    def test_old_settings_files_load_both_advanced_view_states_collapsed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings.json"
            path.write_text(json.dumps({"pre_roll": 3.0}), encoding="utf-8")
            loaded = SettingsStore(path).load()

        self.assertFalse(loaded.candidate_advanced_expanded)
        self.assertFalse(loaded.overlay_advanced_expanded)

    def test_partial_advanced_view_states_load_saved_field_and_default_the_rest(self):
        candidate_only = AppSettings.from_dict({"candidate_advanced_expanded": True})
        self.assertTrue(candidate_only.candidate_advanced_expanded)
        self.assertFalse(candidate_only.overlay_advanced_expanded)

        overlay_only = AppSettings.from_dict({"overlay_advanced_expanded": True})
        self.assertFalse(overlay_only.candidate_advanced_expanded)
        self.assertTrue(overlay_only.overlay_advanced_expanded)

        invalid_values = AppSettings.from_dict({
            "candidate_advanced_expanded": "yes",
            "overlay_advanced_expanded": 1,
        })
        self.assertFalse(invalid_values.candidate_advanced_expanded)
        self.assertFalse(invalid_values.overlay_advanced_expanded)

    def test_both_advanced_view_states_are_written_to_the_settings_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings.json"
            store = SettingsStore(path)
            store.save(AppSettings(
                candidate_advanced_expanded=True,
                overlay_advanced_expanded=True,
            ))

            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(raw["candidate_advanced_expanded"])
            self.assertTrue(raw["overlay_advanced_expanded"])
            loaded = store.load()
            self.assertTrue(loaded.candidate_advanced_expanded)
            self.assertTrue(loaded.overlay_advanced_expanded)

    def test_old_settings_files_get_driver_filter_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings.json"
            path.write_text(json.dumps({"pre_roll": 3.0}), encoding="utf-8")
            loaded = SettingsStore(path).load()

        self.assertEqual([], loaded.excluded_drivers)
        self.assertFalse(loaded.hide_excluded)
        self.assertFalse(loaded.event_types_expanded)
        self.assertFalse(loaded.drivers_expanded)
        # An unrelated saved setting keeps its value.
        self.assertEqual(3.0, loaded.pre_roll)

    def test_driver_filter_settings_round_trip_through_the_store(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings.json"
            path.write_text(json.dumps({
                "pre_roll": 3.5,
                "filters": {"spin": False},
                "excluded_drivers": [
                    {"car_idx": 2, "driver_name": "Ada"},
                    {"car_idx": 7, "driver_name": "Grace"},
                ],
                "hide_excluded": True,
                "event_types_expanded": True,
                "drivers_expanded": False,
            }), encoding="utf-8")
            store = SettingsStore(path)
            loaded = store.load()

            expected_exclusions = [
                {"car_idx": 2, "driver_name": "Ada"},
                {"car_idx": 7, "driver_name": "Grace"},
            ]
            self.assertEqual(expected_exclusions, loaded.excluded_drivers)
            self.assertTrue(loaded.hide_excluded)
            self.assertTrue(loaded.event_types_expanded)
            self.assertFalse(loaded.drivers_expanded)
            self.assertEqual(3.5, loaded.pre_roll)
            self.assertFalse(loaded.filters["spin"])

            store.save(loaded)
            saved = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(expected_exclusions, saved["excluded_drivers"])
        self.assertTrue(saved["hide_excluded"])
        self.assertTrue(saved["event_types_expanded"])
        self.assertFalse(saved["drivers_expanded"])
        self.assertNotIn("included_drivers", saved)
        self.assertEqual(3.5, saved["pre_roll"])
        self.assertFalse(saved["filters"]["spin"])

    def test_invalid_driver_filter_values_fall_back_to_defaults(self):
        loaded = AppSettings.from_dict({
            "excluded_drivers": "Ada",
            "hide_excluded": "yes",
            "event_types_expanded": 1,
            "drivers_expanded": None,
        })
        self.assertEqual([], loaded.excluded_drivers)
        self.assertFalse(loaded.hide_excluded)
        self.assertFalse(loaded.event_types_expanded)
        self.assertFalse(loaded.drivers_expanded)

        partial = AppSettings.from_dict({
            "excluded_drivers": [
                {"car_idx": 2, "driver_name": "Ada"},
                {"car_idx": "6", "driver_name": "Numeric"},
                {"car_idx": 3},
                {"driver_name": "No index"},
                {"car_idx": 4, "driver_name": ""},
                {"car_idx": "bad", "driver_name": "Bad"},
                {"car_idx": True, "driver_name": "Boolean index"},
                {"car_idx": 5, "driver_name": 42},
                "not a mapping",
                {"car_idx": 2, "driver_name": "Ada"},
            ],
        })
        self.assertEqual(
            [
                {"car_idx": 2, "driver_name": "Ada"},
                {"car_idx": 6, "driver_name": "Numeric"},
            ],
            partial.excluded_drivers,
        )

    def test_old_settings_json_gets_overlay_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "settings.json"
            path.write_text(
                json.dumps({"pre_roll": 3.0, "filters": {"near_miss": True}}), encoding="utf-8"
            )
            with patch.dict("os.environ", {
                "USERPROFILE": str(root / "profile"), "APPDATA": str(root)
            }):
                defaults = AppSettings()
                loaded = SettingsStore(path).load()

        self.assertEqual(3.0, loaded.pre_roll)
        self.assertEqual("", loaded.event_name)
        self.assertTrue(loaded.overlay_enabled)
        self.assertEqual(5.0, loaded.intro_seconds)
        self.assertTrue(loaded.broll_enabled)
        self.assertEqual(1, loaded.broll_camera_group)
        self.assertEqual(0, loaded.broll_camera_index)
        self.assertEqual(0, loaded.broll_start_frame)
        self.assertEqual(5.0, loaded.broll_seconds)
        self.assertEqual(0.0, loaded.broll_time_offset)
        self.assertTrue(loaded.leaderboard_enabled)
        self.assertEqual(5, loaded.leaderboard_rows)
        self.assertEqual("Arial", loaded.overlay_font_family)
        self.assertEqual("", loaded.overlay_fonts_dir)
        self.assertEqual(0.0, loaded.overlay_time_offset)
        self.assertEqual(0, loaded.overlay_width)
        self.assertEqual(0, loaded.overlay_height)
        self.assertEqual(0, loaded.overlay_fps)
        self.assertEqual("current", loaded.scan_sessions_mode)
        self.assertEqual([], loaded.scan_session_nums)
        # Missing non-overlay fields take their defaults too, and the saved
        # output folder default stays a normal setting (not a per-run prompt).
        self.assertEqual(defaults.post_roll, loaded.post_roll)
        self.assertEqual(defaults.output_dir, loaded.output_dir)
        self.assertEqual(defaults.video_dir, loaded.video_dir)
        self.assertEqual(defaults.auto_camera, loaded.auto_camera)
        self.assertEqual(defaults.camera_group, loaded.camera_group)
        self.assertEqual(defaults.camera_group_name, loaded.camera_group_name)
        self.assertEqual(defaults.camera_index, loaded.camera_index)
        self.assertEqual(defaults.race_start_enabled, loaded.race_start_enabled)
        self.assertEqual(defaults.race_start_auto_detect, loaded.race_start_auto_detect)
        self.assertEqual(defaults.race_start_camera_group, loaded.race_start_camera_group)
        self.assertEqual(defaults.race_start_camera_index, loaded.race_start_camera_index)
        self.assertEqual(defaults.race_start_corner_mode, loaded.race_start_corner_mode)
        self.assertEqual(defaults.race_start_handoff, loaded.race_start_handoff)
        self.assertEqual(defaults.race_start_search_seconds, loaded.race_start_search_seconds)
        for name in (
            "race_start", "replay_marker", "player_incident", "spin", "offtrack"
        ):
            with self.subTest(filter=name):
                self.assertEqual(defaults.filters[name], loaded.filters[name])
        # The one filter the old file did specify is preserved.
        self.assertTrue(loaded.filters["near_miss"])

    def test_overlay_values_are_clamped_to_supported_ranges(self):
        loaded = AppSettings.from_dict({
            "event_name": 123,
            "overlay_enabled": "no",
            "intro_seconds": 999,
            "broll_seconds": 0,
            "broll_start_frame": -5,
            "leaderboard_rows": 99,
            "overlay_font_family": None,
            "overlay_width": -1,
            "overlay_height": 99999,
            "overlay_fps": 999,
        })
        self.assertEqual("", loaded.event_name)
        self.assertTrue(loaded.overlay_enabled)
        self.assertEqual(30.0, loaded.intro_seconds)
        self.assertEqual(1.0, loaded.broll_seconds)
        self.assertEqual(0, loaded.broll_start_frame)
        self.assertEqual(12, loaded.leaderboard_rows)
        self.assertEqual("Arial", loaded.overlay_font_family)
        self.assertEqual(0, loaded.overlay_width)
        self.assertEqual(4320, loaded.overlay_height)
        self.assertEqual(240, loaded.overlay_fps)

    def test_default_candidate_thresholds_are_a_fresh_copy(self):
        defaults = settings_module.DEFAULT_CANDIDATE_THRESHOLDS
        first = AppSettings()
        second = AppSettings()

        self.assertEqual(defaults, first.candidate_thresholds)
        first.candidate_thresholds["spin"] = 9.0

        self.assertEqual(defaults["spin"], second.candidate_thresholds["spin"])
        self.assertEqual(1.15, defaults["spin"])
        self.assertIsInstance(first.candidate_thresholds["player_incident"], int)
        self.assertIsInstance(first.candidate_thresholds["offtrack"], int)

    def test_old_settings_file_gets_all_candidate_threshold_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings.json"
            path.write_text(json.dumps({"pre_roll": 3.0}), encoding="utf-8")
            loaded = SettingsStore(path).load()

        defaults = settings_module.DEFAULT_CANDIDATE_THRESHOLDS
        self.assertEqual(defaults, loaded.candidate_thresholds)
        for key in (
            "player_incident", "offtrack", "spin", "near_miss"
        ):
            with self.subTest(key=key):
                self.assertEqual(defaults[key], loaded.candidate_thresholds[key])

    def test_partial_candidate_thresholds_keep_saved_keys_and_default_the_rest(self):
        loaded = AppSettings.from_dict({
            "filters": {"crash": True},
            "candidate_thresholds": {
                "spin": 2.5, "near_miss": 0.0001, "crash": 9.5, "unknown_key": 99
            },
        })

        expected = settings_module.DEFAULT_CANDIDATE_THRESHOLDS.copy()
        expected.update({"spin": 2.5, "near_miss": 0.0001})
        self.assertEqual(expected, loaded.candidate_thresholds)
        self.assertNotIn("unknown_key", loaded.candidate_thresholds)
        self.assertNotIn("crash", loaded.candidate_thresholds)
        self.assertNotIn("crash", loaded.filters)

        # A saved non-mapping value leaves every threshold at its default.
        self.assertEqual(
            settings_module.DEFAULT_CANDIDATE_THRESHOLDS,
            AppSettings.from_dict({"candidate_thresholds": []}).candidate_thresholds,
        )

    def test_candidate_thresholds_clamp_invalid_and_out_of_range_values(self):
        cases = [
            ("player_incident", -5, 1),
            ("player_incident", 999, 50),
            ("player_incident", "bad", 1),
            ("player_incident", None, 1),
            ("offtrack", 0, 1),
            ("offtrack", 999, 20),
            ("offtrack", "bad", 1),
            ("spin", 0, 0.1),
            ("spin", 999, 10.0),
            ("spin", "bad", 1.15),
            ("near_miss", 0, 0.000001),
            ("near_miss", 1, 0.01),
            ("near_miss", "bad", 0.00035),
        ]
        for key, raw, expected in cases:
            with self.subTest(key=key, raw=raw):
                loaded = AppSettings.from_dict(
                    {"candidate_thresholds": {key: raw}}
                )
                self.assertEqual(expected, loaded.candidate_thresholds[key])

    def test_fresh_settings_omit_removed_candidate_source_and_threshold(self):
        defaults = AppSettings()
        saved = defaults.to_dict()

        self.assertNotIn("crash", defaults.filters)
        self.assertNotIn("crash", defaults.candidate_thresholds)
        self.assertNotIn("crash", settings_module.CANDIDATE_THRESHOLD_LIMITS)
        self.assertNotIn("crash", saved["filters"])
        self.assertNotIn("crash", saved["candidate_thresholds"])
        self.assertEqual(
            {"player_incident", "offtrack", "spin", "near_miss"},
            set(defaults.candidate_thresholds),
        )

    def test_legacy_crash_keys_load_ignored_and_are_omitted_on_next_save(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings.json"
            path.write_text(json.dumps({
                "filters": {"crash": True, "spin": False},
                "candidate_thresholds": {
                    "player_incident": 2,
                    "offtrack": 3,
                    "spin": 2.25,
                    "crash": 9.5,
                    "near_miss": 0.0002,
                },
            }), encoding="utf-8")
            store = SettingsStore(path)
            loaded = store.load()

            self.assertNotIn("crash", loaded.filters)
            self.assertNotIn("crash", loaded.candidate_thresholds)
            self.assertFalse(hasattr(loaded, "crash"))
            self.assertFalse(loaded.filters["spin"])
            self.assertEqual(2, loaded.candidate_thresholds["player_incident"])
            self.assertEqual(3, loaded.candidate_thresholds["offtrack"])
            self.assertEqual(2.25, loaded.candidate_thresholds["spin"])
            self.assertEqual(0.0002, loaded.candidate_thresholds["near_miss"])

            store.save(loaded)
            saved = json.loads(path.read_text(encoding="utf-8"))

        self.assertNotIn("crash", saved["filters"])
        self.assertNotIn("crash", saved["candidate_thresholds"])
        self.assertEqual(2, saved["candidate_thresholds"]["player_incident"])
        self.assertEqual(3, saved["candidate_thresholds"]["offtrack"])
        self.assertEqual(2.25, saved["candidate_thresholds"]["spin"])
        self.assertEqual(0.0002, saved["candidate_thresholds"]["near_miss"])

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
                profile / "OneDrive" / "Videos" / "irHighlights",
                settings_module.default_output_dir(),
            )

    def test_default_settings_path_uses_irhighlights(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict("os.environ", {"APPDATA": temporary}):
                store = SettingsStore()
        self.assertEqual(Path(temporary) / "irHighlights" / "settings.json", store.path)

    def test_saved_output_dir_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            saved = str(root / "custom" / "highlights")
            path = root / "settings.json"
            path.write_text(json.dumps({"output_dir": saved}), encoding="utf-8")
            loaded = SettingsStore(path).load()
        self.assertEqual(saved, loaded.output_dir)

    def test_defaults_use_short_clips_and_chase_camera(self):
        settings = AppSettings()
        self.assertEqual(4.0, settings.pre_roll)
        self.assertEqual(2.0, settings.post_roll)
        self.assertEqual("Chase", settings.camera_group_name)
        self.assertEqual(0, settings.camera_index)

    def test_camera_group_name_resolves_across_group_numbers(self):
        groups = [
            {"group_num": 4, "name": "TV1"},
            {"group_num": 9, "name": "Chase"},
        ]
        self.assertEqual(9, settings_module.resolve_camera_group_number(groups, "chase", 1))
        self.assertEqual(1, settings_module.resolve_camera_group_number(groups, "Far Chase", 1))

    def test_invalid_values_are_clamped_to_safe_defaults_or_ranges(self):
        settings = AppSettings.from_dict({
            "pre_roll": "not a number",
            "post_roll": 999,
            "camera_group": -5,
            "camera_group_name": 42,
            "hint_playback_speed": 99,  # obsolete key from older settings files
            "auto_camera": "yes",
            "race_start_camera_group": 0,
            "race_start_corner_mode": "bad",
            "race_start_handoff": "bad",
            "race_start_search_seconds": 9999,
        })
        self.assertEqual(4.0, settings.pre_roll)
        self.assertEqual(90.0, settings.post_roll)
        self.assertEqual(1, settings.camera_group)
        self.assertEqual("Chase", settings.camera_group_name)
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
            ({"pre_roll": None}, "pre_roll", 4.0),
            ({"post_roll": -3}, "post_roll", 0.0),
            ({"post_roll": 1_000}, "post_roll", 90.0),
            ({"post_roll": "not a number"}, "post_roll", 2.0),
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
