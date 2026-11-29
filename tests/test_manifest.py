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
