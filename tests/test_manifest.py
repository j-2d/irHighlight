import json
import tempfile
import unittest
from pathlib import Path

from app.core.event_identity import (
    PROVENANCE_CANDIDATE,
    PROVENANCE_RACE_START,
    PROVENANCE_REPLAY_MARKER,
    make_event_id,
)
from app.core.manifest import CURRENT_SCHEMA_VERSION, load_manifest, migrate_manifest
from app.core.models import Incident


def old_manifest() -> dict:
    return {
        "schema_version": 2,
        "created_at": "2026-11-27T12:00:00",
        "events": [
            {
                "time": 10.0, "kind": "Replay incident marker", "severity": "Official",
                "description": "marker", "frame": 600, "session_num": 0,
                "source": "iRacing replay marker", "event_id": "old-marker-id",
            },
            {
                "time": 1.0, "kind": "Race start", "severity": "Info",
                "description": "start", "frame": 60, "session_num": 0,
                "source": "Race start detector", "event_id": "old-race-start-id",
            },
            {
                "time": 11.0, "kind": "Spin", "severity": "Medium",
                "description": "yaw", "frame": 660, "session_num": 0,
                "source": "Telemetry heuristic", "event_id": "old-candidate-id",
            },
        ],
    }


class ManifestTests(unittest.TestCase):
    def test_old_manifest_loads_with_provenance_defaults_and_preserved_ids(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "highlight_manifest.json"
            path.write_text(json.dumps(old_manifest()), encoding="utf-8")

            manifest = load_manifest(path)

        self.assertEqual(CURRENT_SCHEMA_VERSION, manifest["schema_version"])
        self.assertEqual(3, len(manifest["events"]))
        marker, race_start, candidate = manifest["events"]
        self.assertTrue(all(isinstance(event, Incident) for event in manifest["events"]))
        self.assertEqual(PROVENANCE_REPLAY_MARKER, marker.provenance)
        self.assertEqual(PROVENANCE_RACE_START, race_start.provenance)
        self.assertEqual(PROVENANCE_CANDIDATE, candidate.provenance)
        self.assertIsNone(marker.severity)
        self.assertIsNone(race_start.severity)
        self.assertEqual("Medium", candidate.severity)
        self.assertEqual(["old-marker-id", "old-race-start-id", "old-candidate-id"],
                         [event.event_id for event in manifest["events"]])
        self.assertEqual(["", "", ""], [event.replay_tape_id for event in manifest["events"]])

    def test_legacy_manifest_gets_strict_contract_defaults_without_a_final_video(self):
        raw = old_manifest()
        raw["combined_output"] = "C:/old/highlights.mp4"

        migrated = migrate_manifest(raw)

        self.assertEqual(4, CURRENT_SCHEMA_VERSION)
        self.assertEqual(4, migrated["schema_version"])
        self.assertEqual("native_only", migrated["output_mode"])
        self.assertEqual("unknown", migrated["run_status"])
        self.assertEqual({
            "native_clips": "unknown",
            "combined_video": "success",
            "presentation": "unknown",
        }, migrated["stages"])
        # A legacy combined output is still the Combined video, never a Final video.
        self.assertEqual("C:/old/highlights.mp4", migrated["combined_output"])
        self.assertIsNone(migrated["final_output"])
        self.assertEqual(
            ["old-marker-id", "old-race-start-id", "old-candidate-id"],
            [event["event_id"] for event in migrated["events"]],
        )
        self.assertEqual(PROVENANCE_REPLAY_MARKER, migrated["events"][0]["provenance"])
        self.assertNotIn("final_output", raw)
        self.assertNotIn("stages", raw)

    def test_cancelled_legacy_manifest_is_stopped_and_future_schema_keeps_its_version(self):
        raw = old_manifest()
        raw["cancelled"] = True

        migrated = migrate_manifest(raw)

        self.assertEqual("stopped", migrated["run_status"])
        raw["schema_version"] = 99
        future = migrate_manifest(raw)
        self.assertEqual(99, future["schema_version"])
        self.assertEqual("stopped", future["run_status"])
        self.assertIsNone(future["final_output"])

    def test_final_output_is_derived_only_from_a_successful_render(self):
        raw = old_manifest()
        raw["overlay_settings"] = {"overlay_enabled": True}
        raw["render"] = {"attempted": True, "final_ok": True, "output": "C:/run/highlights.mp4"}

        migrated = migrate_manifest(raw)

        self.assertEqual("overlays", migrated["output_mode"])
        self.assertEqual("C:/run/highlights.mp4", migrated["final_output"])
        self.assertEqual("success", migrated["stages"]["presentation"])

        failed = dict(raw, render={"attempted": True, "final_ok": False, "error": "no libass"})
        self.assertIsNone(migrate_manifest(failed)["final_output"])

    def test_migrate_does_not_downgrade_a_future_schema(self):
        raw = old_manifest()
        raw["schema_version"] = 99

        migrated = migrate_manifest(raw)

        self.assertEqual(99, migrated["schema_version"])
        self.assertEqual(PROVENANCE_REPLAY_MARKER, migrated["events"][0]["provenance"])
        self.assertNotIn("severity", migrated["events"][0])
        self.assertEqual("old-marker-id", migrated["events"][0]["event_id"])
        # The input is not mutated.
        self.assertEqual("Official", raw["events"][0]["severity"])

    def test_new_style_manifest_round_trips_candidate_severity(self):
        candidate = Incident(
            time=11.0, kind="Spin", severity="High", description="yaw",
            frame=660, source="Telemetry heuristic",
            provenance=PROVENANCE_CANDIDATE, replay_tape_id="tape-a",
            event_id=make_event_id("tape-a", 660, "Spin"),
        )
        marker = Incident(
            time=10.0, kind="Replay incident marker", severity="Official",
            description="marker", frame=600, source="iRacing replay marker",
            provenance=PROVENANCE_REPLAY_MARKER, replay_tape_id="tape-a",
            event_id=make_event_id("tape-a", 600, "Replay incident marker"),
        )
        raw = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "events": [marker.to_dict(), candidate.to_dict()],
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "manifest.json"
            path.write_text(json.dumps(raw), encoding="utf-8")

            loaded = load_manifest(path)

        self.assertEqual(CURRENT_SCHEMA_VERSION, loaded["schema_version"])
        self.assertEqual(marker.event_id, loaded["events"][0].event_id)
        self.assertEqual(PROVENANCE_REPLAY_MARKER, loaded["events"][0].provenance)
        self.assertIsNone(loaded["events"][0].severity)
        self.assertEqual(candidate.event_id, loaded["events"][1].event_id)
        self.assertEqual("High", loaded["events"][1].severity)
        self.assertEqual("tape-a", loaded["events"][1].replay_tape_id)

    def test_unknown_event_keys_are_ignored(self):
        raw = old_manifest()
        raw["events"][0]["future_field"] = {"unknown": True}
        migrated = migrate_manifest(raw)

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "manifest.json"
            path.write_text(json.dumps(migrated), encoding="utf-8")
            event = load_manifest(path)["events"][0]

        self.assertFalse(hasattr(event, "future_field"))
        self.assertEqual("old-marker-id", event.event_id)


if __name__ == "__main__":
    unittest.main()
