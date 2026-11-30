import unittest

from app.core.detector import IncidentDetector, SURFACE_OFF_TRACK, SURFACE_ON_TRACK
from app.core.event_identity import PROVENANCE_CANDIDATE
from app.core.models import TelemetrySample


def sample(**overrides):
    values = {
        "replay_time": 10.0,
        "frame": 600,
        "frame_end": 1_200,
        "player_car_idx": 3,
        "player_incidents": 0,
        "player_track_surface": SURFACE_ON_TRACK,
        "speed_mps": 30.0,
        "yaw_rate": 0.0,
        "lat_accel": 0.0,
        "long_accel": 0.0,
        "car_track_surfaces": [SURFACE_ON_TRACK] * 4,
        "car_lap_dist_pct": [0.1, 0.2, 0.3, 0.4],
        "replay_session_num": 1,
        "is_replay_playing": True,
    }
    values.update(overrides)
    return TelemetrySample(**values)


class IncidentDetectorTests(unittest.TestCase):
    def test_player_counter_event_preserves_frame_and_session(self):
        detector = IncidentDetector()
        detector.feed(sample())
        events = detector.feed(sample(replay_time=11.0, frame=660, player_incidents=2))

        self.assertEqual(1, len(events))
        event = events[0]
        self.assertEqual("Player incident count", event.kind)
        self.assertEqual("Player telemetry", event.source)
        self.assertEqual(660, event.frame)
        self.assertEqual(1, event.session_num)

    def test_detector_attaches_driver_name_from_mapping(self):
        detector = IncidentDetector(driver_names={3: "Alice"})
        detector.feed(sample())
        events = detector.feed(sample(replay_time=11.0, frame=660, player_incidents=2))

        self.assertEqual(1, len(events))
        self.assertEqual(3, events[0].car_idx)
        self.assertEqual("Alice", events[0].driver_name)

        # Without a mapping (or a car index) the column stays blank.
        plain = IncidentDetector()
        plain.feed(sample())
        self.assertEqual("", plain.feed(sample(replay_time=11.0, frame=660,
                                               player_incidents=2))[0].driver_name)
        unnamed = IncidentDetector(driver_names={})
        unnamed.feed(sample())
        event = unnamed.feed(sample(replay_time=11.0, frame=660, player_incidents=2))[0]
        self.assertEqual("", event.driver_name)

    def test_near_miss_hint_records_both_car_indexes(self):
        detector = IncidentDetector(driver_names={0: "Alice", 1: "Bob"})
        detector.feed(sample())
        events = detector.feed(
            sample(
                replay_time=11.0,
                frame=660,
                car_lap_dist_pct=[0.1000, 0.1002, 0.3, 0.4],
            )
        )

        self.assertEqual(1, len(events))
        event = events[0]
        self.assertEqual("Near-miss candidate", event.kind)
        self.assertEqual(0, event.car_idx)
        self.assertEqual(1, event.car_idx_b)
        self.assertEqual("Alice", event.driver_name)

        # Other telemetry hints do not acquire a phantom second car.
        detector.feed(sample(replay_time=20.0, frame=1_200, player_incidents=2))
        self.assertIsNone(detector.events[-1].car_idx_b)

    def test_offtrack_candidate_has_telemetry_source(self):
        detector = IncidentDetector()
        detector.feed(sample())
        events = detector.feed(
            sample(
                replay_time=20.0,
                frame=1_200,
                car_track_surfaces=[SURFACE_ON_TRACK, SURFACE_OFF_TRACK,
                                    SURFACE_ON_TRACK, SURFACE_ON_TRACK],
            )
        )

        self.assertEqual(1, len(events))
        self.assertEqual("Off-track", events[0].kind)
        self.assertEqual("Telemetry heuristic", events[0].source)
        self.assertEqual(1_200, events[0].frame)

    def test_pit_stall_entry_is_not_off_track_but_leaving_track_is(self):
        detector = IncidentDetector()
        detector.feed(sample())

        # irsdk.TrkLoc.in_pit_stall (1) is not irsdk.TrkLoc.off_track (0).
        events = detector.feed(
            sample(replay_time=20.0, frame=1_200,
                   car_track_surfaces=[SURFACE_ON_TRACK, 1,
                                       SURFACE_ON_TRACK, SURFACE_ON_TRACK])
        )
        self.assertEqual([], events)

        # A genuine transition from on_track to off_track still fires.
        events = detector.feed(
            sample(replay_time=30.0, frame=1_800,
                   car_track_surfaces=[SURFACE_ON_TRACK, SURFACE_OFF_TRACK,
                                       SURFACE_ON_TRACK, SURFACE_ON_TRACK])
        )
        self.assertEqual(1, len(events))
        self.assertEqual("Off-track", events[0].kind)
        self.assertEqual(1, events[0].car_idx)
        self.assertEqual(1_800, events[0].frame)

    def test_dynamic_candidate_rules(self):
        cases = [
            ("Spin", {"yaw_rate": 1.4}, "Medium", "High yaw rate"),
        ]
        for kind, overrides, severity, description in cases:
            with self.subTest(kind=kind, overrides=overrides):
                detector = IncidentDetector()
                detector.feed(sample())
                events = detector.feed(
                    sample(replay_time=11.0, frame=660, **overrides)
                )

                self.assertEqual(1, len(events))
                self.assertEqual(kind, events[0].kind)
                self.assertEqual(PROVENANCE_CANDIDATE, events[0].provenance)
                self.assertEqual(severity, events[0].severity)
                self.assertEqual("Telemetry heuristic", events[0].source)
                self.assertEqual(3, events[0].car_idx)
                self.assertIn(description, events[0].description)

        # Extreme lateral or longitudinal acceleration is no longer a Candidate.
        for overrides in ({"lat_accel": 30.0}, {"long_accel": -30.0}):
            with self.subTest(overrides=overrides):
                detector = IncidentDetector()
                detector.feed(sample())
                events = detector.feed(
                    sample(replay_time=11.0, frame=660, **overrides)
                )
                self.assertEqual([], events)

    def test_near_miss_gap_handling(self):
        cases = [
            ("close gap", [0.5, 0.5001, 0.6, 0.7], True),
            ("wrap-around gap", [0.9999, 0.0, 0.6, 0.7], True),
            ("negative pct ignored", [0.5, -1.0, 0.5002, 0.7], True),
            ("only negative pcts", [-0.0001, 0.0, 0.6, 0.7], False),
        ]
        for label, lap_pct, expected in cases:
            with self.subTest(case=label):
                detector = IncidentDetector()
                detector.feed(sample())
                events = detector.feed(
                    sample(replay_time=11.0, frame=660, car_lap_dist_pct=lap_pct)
                )

                self.assertEqual(1 if expected else 0, len(events))
                if expected:
                    self.assertEqual("Near-miss candidate", events[0].kind)
                    self.assertEqual("Low", events[0].severity)
                    self.assertIn("very small longitudinal track gap", events[0].description)
                    self.assertEqual("Telemetry heuristic", events[0].source)

    def test_cooldown_suppresses_repeat_candidates(self):
        detector = IncidentDetector()
        detector.feed(sample())
        detector.feed(sample(replay_time=11.0, frame=660, yaw_rate=1.4))
        self.assertEqual(1, len(detector.events))

        # A high-g sample produces no Candidate at all, and a second
        # qualifying Spin sample inside the twelve-second cooldown is suppressed.
        detector.feed(sample(replay_time=12.0, frame=720, lat_accel=30.0))
        self.assertEqual(1, len(detector.events))
        detector.feed(sample(replay_time=14.0, frame=840, yaw_rate=1.4))
        self.assertEqual(1, len(detector.events))
        detector.feed(sample(replay_time=23.0, frame=1_380, long_accel=-30.0))
        self.assertEqual(1, len(detector.events))

        # Once the cooldown expires the same rule can fire again.
        events = detector.feed(sample(replay_time=24.0, frame=1_440, yaw_rate=1.4))
        self.assertEqual(2, len(events))
        self.assertEqual([11.0, 24.0], [event.time for event in events])

    def test_offtrack_after_a_shorter_previous_surface_list(self):
        detector = IncidentDetector()
        detector.feed(sample(car_track_surfaces=[SURFACE_ON_TRACK]))

        events = detector.feed(
            sample(replay_time=20.0, frame=1_200,
                   car_track_surfaces=[SURFACE_ON_TRACK, SURFACE_OFF_TRACK,
                                       SURFACE_ON_TRACK])
        )

        self.assertEqual(1, len(events))
        self.assertEqual("Off-track", events[0].kind)
        self.assertEqual(1, events[0].car_idx)

    def test_simultaneous_rules_each_emit_a_candidate(self):
        detector = IncidentDetector()
        detector.feed(sample())
        events = detector.feed(
            sample(
                replay_time=11.0,
                frame=660,
                player_incidents=2,
                yaw_rate=1.4,
                lat_accel=30.0,
                car_track_surfaces=[SURFACE_OFF_TRACK, SURFACE_ON_TRACK,
                                    SURFACE_ON_TRACK, SURFACE_ON_TRACK],
                car_lap_dist_pct=[0.5, 0.5001, 0.6, 0.7],
            )
        )

        self.assertEqual(
            ["Player incident count", "Off-track", "Spin", "Near-miss candidate"],
            [event.kind for event in events],
        )
        self.assertEqual([3, 0, 3, 0], [event.car_idx for event in events])

    def test_each_candidate_threshold_suppresses_only_its_own_kind(self):
        all_kinds = {
            "Player incident count", "Off-track", "Spin", "Near-miss candidate",
        }
        cases = [
            ("Player incident count", {"player_incident": 3}),
            ("Off-track", {"offtrack": 2}),
            ("Spin", {"spin": 1.5}),
            ("Near-miss candidate", {"near_miss": 0.00005}),
        ]
        for kind, thresholds in cases:
            with self.subTest(kind=kind, thresholds=thresholds):
                detector = IncidentDetector(thresholds=thresholds)
                detector.feed(sample())
                events = detector.feed(
                    sample(
                        replay_time=11.0,
                        frame=660,
                        player_incidents=2,
                        yaw_rate=1.4,
                        lat_accel=30.0,
                        car_track_surfaces=[SURFACE_OFF_TRACK, SURFACE_ON_TRACK,
                                            SURFACE_ON_TRACK, SURFACE_ON_TRACK],
                        car_lap_dist_pct=[0.5, 0.5001, 0.6, 0.7],
                    )
                )

                self.assertEqual(3, len(events))
                self.assertEqual(all_kinds - {kind}, {event.kind for event in events})
                self.assertTrue(
                    all(event.provenance == PROVENANCE_CANDIDATE for event in events)
                )

    def test_offtrack_threshold_two_fires_on_second_consecutive_sample_only(self):
        detector = IncidentDetector(thresholds={"offtrack": 2})
        detector.feed(sample())
        surfaces = [SURFACE_OFF_TRACK, SURFACE_ON_TRACK,
                    SURFACE_ON_TRACK, SURFACE_ON_TRACK]

        first = detector.feed(
            sample(replay_time=11.0, frame=660, car_track_surfaces=surfaces)
        )
        self.assertEqual([], first)

        second = detector.feed(
            sample(replay_time=12.0, frame=720, car_track_surfaces=surfaces)
        )
        self.assertEqual(1, len(second))
        event = second[0]
        self.assertEqual("Off-track", event.kind)
        self.assertEqual(0, event.car_idx)
        self.assertEqual(720, event.frame)
        self.assertEqual("Low", event.severity)

        # Remaining off-track in the same episode does not emit another Candidate.
        previous_count = len(detector.events)
        third = detector.feed(
            sample(replay_time=13.0, frame=780, car_track_surfaces=surfaces)
        )
        self.assertEqual(previous_count, len(third))
        self.assertEqual([720], [event.frame for event in third
                                 if event.kind == "Off-track"])

    def test_lower_near_miss_threshold_suppresses_gap_accepted_by_default(self):
        lap_pct = [0.5, 0.5001, 0.6, 0.7]  # 0.0001 lap longitudinal gap

        default_detector = IncidentDetector()
        default_detector.feed(sample())
        accepted = default_detector.feed(
            sample(replay_time=11.0, frame=660, car_lap_dist_pct=lap_pct)
        )
        self.assertEqual(["Near-miss candidate"], [event.kind for event in accepted])

        strict_detector = IncidentDetector(thresholds={"near_miss": 0.00005})
        strict_detector.feed(sample())
        suppressed = strict_detector.feed(
            sample(replay_time=11.0, frame=660, car_lap_dist_pct=lap_pct)
        )
        self.assertEqual([], suppressed)

    def test_rediscovery_on_same_tape_frame_and_kind_keeps_the_event_id(self):
        def discover(tape_id):
            detector = IncidentDetector()
            detector.feed(sample(replay_tape_id=tape_id))
            return detector.feed(sample(
                replay_time=11.0, frame=660, player_incidents=2,
                replay_tape_id=tape_id,
            ))[0]

        first = discover("tape-a")
        repeat = discover("tape-a")
        other_tape = discover("tape-b")

        self.assertEqual(PROVENANCE_CANDIDATE, first.provenance)
        self.assertEqual("High", first.severity)
        self.assertEqual("tape-a", first.replay_tape_id)
        self.assertEqual(first.event_id, repeat.event_id)
        self.assertNotEqual(first.event_id, other_tape.event_id)

    def test_two_cars_off_track_on_one_frame_get_distinct_ids_and_both_are_kept(self):
        def feed_tape(detector):
            detector.feed(sample(replay_tape_id="tape-a"))
            return detector.feed(sample(
                replay_time=11.0,
                frame=660,
                replay_tape_id="tape-a",
                car_track_surfaces=[
                    SURFACE_OFF_TRACK, SURFACE_OFF_TRACK,
                    SURFACE_ON_TRACK, SURFACE_ON_TRACK,
                ],
            ))

        events = feed_tape(IncidentDetector())
        off_track = [event for event in events if event.kind == "Off-track"]

        self.assertEqual(2, len(events))
        self.assertEqual([0, 1], [event.car_idx for event in off_track])
        self.assertEqual(2, len({event.event_id for event in off_track}))

        repeat = [event for event in feed_tape(IncidentDetector())
                  if event.kind == "Off-track"]
        self.assertEqual(
            {event.event_id for event in off_track},
            {event.event_id for event in repeat},
        )


if __name__ == "__main__":
    unittest.main()
