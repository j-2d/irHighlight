import unittest

from app.core.detector import IncidentDetector
from app.core.models import TelemetrySample


def sample(**overrides):
    values = {
        "replay_time": 10.0,
        "frame": 600,
        "frame_end": 1_200,
        "player_car_idx": 3,
        "player_incidents": 0,
        "player_track_surface": 3,
        "speed_mps": 30.0,
        "yaw_rate": 0.0,
        "lat_accel": 0.0,
        "long_accel": 0.0,
        "car_track_surfaces": [3, 3, 3, 3],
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
                car_track_surfaces=[3, 0, 3, 3],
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
            sample(replay_time=20.0, frame=1_200, car_track_surfaces=[3, 1, 3, 3])
        )
        self.assertEqual([], events)

        # A genuine transition from on_track (3) to off_track (0) still fires.
        events = detector.feed(
            sample(replay_time=30.0, frame=1_800, car_track_surfaces=[3, 0, 3, 3])
        )
        self.assertEqual(1, len(events))
        self.assertEqual("Off-track", events[0].kind)
        self.assertEqual(1, events[0].car_idx)
        self.assertEqual(1_800, events[0].frame)


if __name__ == "__main__":
    unittest.main()
