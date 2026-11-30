import unittest

from app.core.event_identity import (
    PROVENANCE_CANDIDATE,
    PROVENANCE_RACE_START,
    PROVENANCE_REPLAY_MARKER,
    infer_provenance,
    make_event_id,
    provenance_label,
)
from app.core.models import Incident


class EventIdentityTests(unittest.TestCase):
    def test_id_is_stable_for_same_tape_frame_and_kind(self):
        first = make_event_id("tape-a", 600, "Spin")
        second = make_event_id("tape-a", 600, "Spin")

        self.assertEqual(first, second)
        self.assertTrue(first.startswith("evt-"))

    def test_each_identity_axis_changes_the_id(self):
        baseline = make_event_id("tape-a", 600, "Spin")

        self.assertNotEqual(baseline, make_event_id("tape-b", 600, "Spin"))
        self.assertNotEqual(baseline, make_event_id("tape-a", 601, "Spin"))
        self.assertNotEqual(baseline, make_event_id("tape-a", 600, "Off-track"))

    def test_discriminator_separates_events_sharing_an_identity_tuple(self):
        baseline = make_event_id("tape-a", 600, "Off-track")

        self.assertEqual(baseline, make_event_id("tape-a", 600, "Off-track"))
        self.assertNotEqual(
            baseline, make_event_id("tape-a", 600, "Off-track", "car-0:none")
        )
        self.assertNotEqual(
            make_event_id("tape-a", 600, "Off-track", "car-0:none"),
            make_event_id("tape-a", 600, "Off-track", "car-1:none"),
        )

    def test_identity_requires_an_integer_frame(self):
        with self.assertRaises(ValueError):
            make_event_id("tape-a", None, "Spin")

    def test_provenance_is_inferred_independently_of_severity(self):
        cases = [
            ("Replay incident marker", "iRacing replay marker", PROVENANCE_REPLAY_MARKER),
            ("Contact marker", "iRacing replay marker", PROVENANCE_REPLAY_MARKER),
            ("Race start", "Race start detector", PROVENANCE_RACE_START),
            ("Spin", "Telemetry heuristic", PROVENANCE_CANDIDATE),
            ("Player incident count", "Player telemetry", PROVENANCE_CANDIDATE),
            ("Possible crash", "Telemetry heuristic", PROVENANCE_CANDIDATE),
            ("Unknown legacy kind", "legacy", PROVENANCE_CANDIDATE),
        ]
        for kind, source, expected in cases:
            with self.subTest(kind=kind, source=source):
                self.assertEqual(expected, infer_provenance(kind, source))

    def test_non_candidates_cannot_carry_severity(self):
        marker = Incident(
            time=1.0, kind="Replay incident marker", severity="Official",
            description="marker", source="iRacing replay marker",
        )
        race_start = Incident(
            time=1.0, kind="Race start", severity="Info",
            description="start", source="Race start detector",
        )
        candidate = Incident(
            time=1.0, kind="Spin", severity="Medium",
            description="yaw", source="Telemetry heuristic",
        )

        self.assertEqual(PROVENANCE_REPLAY_MARKER, marker.provenance)
        self.assertIsNone(marker.severity)
        self.assertNotIn("severity", marker.to_dict())
        self.assertEqual(PROVENANCE_RACE_START, race_start.provenance)
        self.assertIsNone(race_start.severity)
        self.assertNotIn("severity", race_start.to_dict())
        self.assertEqual(PROVENANCE_CANDIDATE, candidate.provenance)
        self.assertEqual("Medium", candidate.severity)
        self.assertEqual("Medium", candidate.to_dict()["severity"])

    def test_provenance_label_only_shows_known_labels(self):
        self.assertEqual("Replay marker", provenance_label("Replay marker"))
        self.assertEqual("Candidate", provenance_label("candidate"))
        self.assertEqual("—", provenance_label(""))
        self.assertEqual("—", provenance_label("Official"))


if __name__ == "__main__":
    unittest.main()
