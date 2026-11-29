import unittest

from app.core.event_identity import PROVENANCE_RACE_START
from app.core.models import TelemetrySample
from app.core.race_start import ManualRaceCorner, ManualRaceStart, build_race_start_incident, detect_first_corner, detect_race_start


def sample(frame, time_s, speed=20.0, yaw=0.0, lat=0.0, lon=0.0, lap_pct=0.01, session=2):
    return TelemetrySample(
        replay_time=time_s,
        frame=frame,
        frame_end=10000,
        player_car_idx=0,
        player_incidents=0,
        player_track_surface=3,
        speed_mps=speed,
        yaw_rate=yaw,
        lat_accel=lat,
        long_accel=lon,
        car_track_surfaces=[3],
        car_lap_dist_pct=[lap_pct],
        replay_session_num=session,
        is_replay_playing=True,
    )


class RaceStartDetectionTests(unittest.TestCase):
    def test_manual_start_wins(self):
        result = detect_race_start([sample(10, 1.0)], manual=ManualRaceStart(frame=123, session_num=2))
        self.assertEqual(123, result["frame"])
        self.assertEqual("manual", result["basis"])

    def test_auto_detect_finds_moving_start(self):
        samples = [sample(i, i / 60, speed=0.5 if i < 30 else 18.0, lap_pct=0.01) for i in range(0, 120)]
        result = detect_race_start(samples, session_types={2: "Race"})
        self.assertIsNotNone(result)
        self.assertEqual("auto", result["basis"])
        self.assertGreaterEqual(result["frame"], 30)

    def test_manual_corner_frame_wins(self):
        result = detect_first_corner([sample(100, 2.0)], start_frame=60, manual=ManualRaceCorner(frame=222))
        self.assertEqual(222, result["frame"])
        self.assertEqual("manual_frame", result["basis"])

    def test_heuristic_corner_detects_braking_and_turn(self):
        samples = []
        for i in range(0, 600):
            t = i / 60
            braking = -4.0 if 300 <= i <= 360 else 0.0
            yaw = 0.35 if 300 <= i <= 360 else 0.0
            lat = 4.0 if 300 <= i <= 360 else 0.0
            samples.append(sample(i, t, speed=30.0, yaw=yaw, lat=lat, lon=braking, lap_pct=min(0.99, i / 2000)))
        result = detect_first_corner(samples, start_frame=100, start_lap_dist_pct=0.05)
        self.assertIsNotNone(result)
        self.assertEqual("heuristic", result["basis"])
        self.assertGreaterEqual(result["frame"], 300)

    def test_build_race_start_incident_includes_camera_plan(self):
        incident = build_race_start_incident(
            start={"frame": 100, "session_num": 2, "session_time": 10.0, "basis": "manual", "confidence": 1.0},
            corner={"frame": 220, "basis": "manual_frame", "confidence": 1.0},
            pre_roll=12.0,
            post_roll=8.0,
            camera_group=4,
            camera_index=0,
            handoff="incident_auto_shot",
            replay_tape_id="tape-a",
        )
        self.assertEqual("Race start", incident.kind)
        self.assertEqual("Race start detector", incident.source)
        self.assertEqual(100, incident.frame)
        self.assertEqual(4, incident.metadata["camera_plan"]["start_camera"]["group"])
        self.assertEqual(220, incident.metadata["camera_plan"]["handoff_trigger"]["frame"])
        self.assertEqual(PROVENANCE_RACE_START, incident.provenance)
        self.assertIsNone(incident.severity)
        self.assertNotIn("severity", incident.to_dict())
        self.assertEqual("tape-a", incident.replay_tape_id)

        repeat = build_race_start_incident(
            start={"frame": 100, "session_num": 2, "session_time": 10.0, "basis": "manual"},
            corner={"frame": 220, "basis": "manual_frame", "confidence": 1.0},
            pre_roll=12.0,
            post_roll=8.0,
            camera_group=4,
            camera_index=0,
            handoff="incident_auto_shot",
            replay_tape_id="tape-a",
        )
        self.assertEqual(incident.event_id, repeat.event_id)

        other_tape = build_race_start_incident(
            start={"frame": 100, "session_num": 2, "session_time": 10.0, "basis": "manual"},
            corner=None,
            pre_roll=12.0,
            post_roll=8.0,
            camera_group=1,
            camera_index=0,
            handoff="incident_auto_shot",
            replay_tape_id="tape-b",
        )
        self.assertNotEqual(incident.event_id, other_tape.event_id)


if __name__ == "__main__":
    unittest.main()
