import importlib.util
import unittest
from unittest.mock import patch

from app.core import sdk_client
from app.core.models import Incident, ReplayState


PYSIDE_AVAILABLE = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(PYSIDE_AVAILABLE, "PySide6 is installed with the application dependencies")
class IRacingGatewayTests(unittest.TestCase):
    def setUp(self):
        from app.core.sdk_client import IRacingGateway

        class RpyPosMode:
            begin = 0

        class RpySrchMode:
            next_incident = 9

        class CameraState:
            use_auto_shot_selection = 0x10

        class csMode:
            at_incident = -3

        class VideoCaptureMode:
            start_video_capture = 1
            end_video_capture = 2

        class FakeModule:
            pass

        FakeModule.RpyPosMode = RpyPosMode
        FakeModule.RpySrchMode = RpySrchMode
        FakeModule.CameraState = CameraState
        FakeModule.csMode = csMode
        FakeModule.VideoCaptureMode = VideoCaptureMode

        class FakeSDK:
            latest = None

            def __init__(self):
                type(self).latest = self
                self.is_connected = True
                self.calls = []
                self.values = {
                    "ReplayFrameNum": 120,
                    "ReplayFrameNumEnd": 480,
                    "ReplaySessionTime": 2.0,
                    "ReplaySessionNum": 0,
                    "IsReplayPlaying": False,
                    "CamCarIdx": 4,
                    "VidCapEnabled": True,
                    "VidCapActive": False,
                    "DriverInfo": {
                        "Drivers": [
                            {"CarIdx": 0, "UserName": "Alice", "AbbrevName": "A"},
                            {"CarIdx": 3, "DisplayName": "Bob"},
                            {"CarIdx": -1, "UserName": "Ignored"},
                            {"CarIdx": 2, "UserName": ""},
                            "malformed entry",
                        ]
                    },
                }

            def startup(self):
                return True

            def shutdown(self):
                self.calls.append(("shutdown",))

            def __getitem__(self, key):
                return self.values[key]

            def replay_set_play_position(self, *args):
                self.calls.append(("seek", *args))
                return -1

            def replay_search(self, *args):
                self.calls.append(("search", *args))
                return -1

            def replay_set_play_speed(self, *args):
                self.calls.append(("speed", *args))
                return -1

            def cam_set_state(self, *args):
                self.calls.append(("camera_state", *args))
                return -1

            def cam_switch_pos(self, *args):
                self.calls.append(("camera", *args))
                return -1

            def video_capture(self, *args):
                self.calls.append(("video", *args))
                return -1

        self.fake_sdk = FakeSDK
        self.gateway = IRacingGateway(sdk_factory=FakeSDK, irsdk_module=FakeModule)

    def test_current_position_seek_uses_current_mode(self):
        self.gateway.connect()
        self.gateway.seek_relative_frame(1)
        self.assertIn(("seek", 1, 1), self.fake_sdk.latest.calls)

    def test_driver_names_parse_driver_info(self):
        self.gateway.connect()

        self.assertEqual({0: "Alice", 3: "Bob"}, self.gateway.driver_names())
        self.assertEqual("Alice", self.gateway.driver_name(0, {0: "Alice"}))
        self.assertEqual("", self.gateway.driver_name(None))
        self.assertEqual("Unknown", self.gateway.driver_name(9, {0: "Alice"}))

        # Session info can be missing right after connecting (async load).
        self.fake_sdk.latest.values.pop("DriverInfo")
        self.assertEqual({}, self.gateway.driver_names())

    def test_video_capture_flags_and_camera_car_idx_are_read(self):
        self.gateway.connect()

        self.assertTrue(self.gateway.vidcap_enabled())
        self.assertFalse(self.gateway.vidcap_active())
        self.assertEqual(4, self.gateway.replay_state().camera_car_idx)

    def test_incident_camera_masks_negative_csmode(self):
        self.gateway.connect()
        self.gateway.set_incident_camera(2, 3)

        self.assertIn(("camera", 0xFFFD, 2, 3), self.fake_sdk.latest.calls)

    def test_paused_replay_with_speed_zero_is_not_reported_playing(self):
        self.gateway.connect()
        self.fake_sdk.latest.values["IsReplayPlaying"] = True
        self.fake_sdk.latest.values["ReplayPlaySpeed"] = 0

        state = self.gateway.replay_state()

        self.assertFalse(state.is_playing)

    def test_session_types_parse_session_info(self):
        self.gateway.connect()
        self.fake_sdk.latest.values["SessionInfo"] = {
            "Sessions": [
                {"SessionNum": 0, "SessionType": "Practice"},
                {"SessionNum": 1, "SessionType": "Lone Qualify"},
                {"SessionNum": 2, "SessionType": "Race"},
            ]
        }

        self.assertEqual(
            {0: "Practice", 1: "Lone Qualify", 2: "Race"},
            self.gateway.session_types(),
        )
        self.assertTrue(self.gateway.is_practice_or_qualifying_session("Practice"))
        self.assertTrue(self.gateway.is_practice_or_qualifying_session("Open Qualify"))
        self.assertFalse(self.gateway.is_practice_or_qualifying_session("Race"))

    def test_supported_sdk_commands_are_used(self):
        self.gateway.connect()
        self.gateway.seek_absolute_frame(360)
        self.gateway.next_incident()
        self.gateway.set_incident_auto_camera(2, 3)
        self.gateway.start_video_capture()
        self.gateway.end_video_capture()

        calls = self.fake_sdk.latest.calls
        self.assertIn(("seek", 0, 360), calls)
        self.assertIn(("search", 9), calls)
        self.assertIn(("camera_state", 0x10), calls)
        self.assertIn(("camera", 0xFFFD, 2, 3), calls)
        self.assertIn(("video", 1), calls)
        self.assertIn(("video", 2), calls)


@unittest.skipUnless(PYSIDE_AVAILABLE, "PySide6 is installed with the application dependencies")
class ReplayJumpWorkerTests(unittest.TestCase):
    def test_stop_is_passed_to_frame_wait_and_cancels_quietly(self):
        from app.core.sdk_client import ReplayJumpWorker

        class Gateway:
            def connect(self):
                return None

            def close(self):
                return None

            def replay_state(self):
                return ReplayState(frame=0, frame_end=600, session_time=0.0,
                                   session_num=0, is_playing=False)

            def pause(self):
                return None

            def seek_absolute_frame(self, frame):
                return None

        def fake_wait(gateway, target_frame, *, timeout=10.0, tolerance=2, stop_requested=None):
            holder["stop"] = stop_requested
            # A cancelled wait yields no state; it must not be reported as a timeout.
            return None

        holder: dict = {}
        incident = Incident(time=1.0, kind="marker", severity="Official",
                            description="test", frame=60)
        worker = ReplayJumpWorker(incident, gateway_factory=Gateway)
        errors = []
        worker.error.connect(errors.append)
        worker.stop()
        with patch.object(sdk_client, "wait_for_frame", fake_wait):
            worker.run()

        self.assertTrue(callable(holder.get("stop")))
        self.assertTrue(holder["stop"]())
        self.assertEqual([], errors)


if __name__ == "__main__":
    unittest.main()
