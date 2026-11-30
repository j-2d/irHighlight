import importlib.util
import unittest

from app.core.sdk_client import IRacingConnectionError


PYSIDE_AVAILABLE = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(PYSIDE_AVAILABLE, "PySide6 is installed with the application dependencies")
class TrackMetadataTests(unittest.TestCase):
    def setUp(self):
        from app.core.sdk_client import IRacingGateway

        class CameraState:
            use_auto_shot_selection = 0x0010

        class csMode:
            at_incident = -3
            at_leader = -2

        class FakeModule:
            pass

        FakeModule.CameraState = CameraState
        FakeModule.csMode = csMode

        class FakeSDK:
            latest = None

            def __init__(self):
                type(self).latest = self
                self.is_connected = True
                self.calls = []
                self.values = {"CamCameraState": 0x0021}

            def startup(self):
                return True

            def shutdown(self):
                return None

            def __getitem__(self, key):
                return self.values[key]

            def cam_set_state(self, *args):
                self.calls.append(("camera_state", *args))
                return -1

            def cam_switch_pos(self, *args):
                self.calls.append(("pos", *args))
                return -1

            def cam_switch_num(self, *args):
                self.calls.append(("num", *args))
                return -1

        self.fake_sdk = FakeSDK
        self.gateway = IRacingGateway(sdk_factory=FakeSDK, irsdk_module=FakeModule)
        self.gateway.connect()

    def test_track_info_from_dict_prefers_display_and_config(self):
        self.fake_sdk.latest.values["WeekendInfo"] = {
            "TrackDisplayName": "Road America",
            "TrackConfigName": "Full Course",
            "TrackName": "road america full",
        }

        self.assertEqual(
            {
                "track_name": "Road America - Full Course",
                "track_display_name": "Road America",
                "track_config_name": "Full Course",
            },
            self.gateway.track_info(),
        )

    def test_track_info_from_object_with_config(self):
        class WeekendInfo:
            TrackDisplayName = "Silverstone Circuit"
            TrackConfigName = "Grand Prix"
            TrackName = "silverstone gp"

        self.fake_sdk.latest.values["WeekendInfo"] = WeekendInfo()

        self.assertEqual("Silverstone Circuit - Grand Prix", self.gateway.track_info()["track_name"])

    def test_track_info_falls_back_to_track_name_then_blank(self):
        self.fake_sdk.latest.values["WeekendInfo"] = {
            "TrackDisplayName": "", "TrackConfigName": "", "TrackName": "Lime Rock Park"
        }
        self.assertEqual(
            {"track_name": "Lime Rock Park", "track_display_name": "Lime Rock Park",
             "track_config_name": ""},
            self.gateway.track_info(),
        )
        self.fake_sdk.latest.values["WeekendInfo"] = {"TrackDisplayName": "Only Display"}
        self.assertEqual("Only Display", self.gateway.track_info()["track_name"])
        self.fake_sdk.latest.values.pop("WeekendInfo")
        self.assertEqual("", self.gateway.track_info()["track_name"])


@unittest.skipUnless(PYSIDE_AVAILABLE, "PySide6 is installed with the application dependencies")
class CameraCommandTests(unittest.TestCase):
    def setUp(self):
        from app.core.sdk_client import IRacingGateway

        class CameraState:
            use_auto_shot_selection = 0x0010

        class csMode:
            at_leader = -2

        class FakeModule:
            pass

        FakeModule.CameraState = CameraState
        FakeModule.csMode = csMode

        class FakeSDK:
            latest = None

            def __init__(self):
                type(self).latest = self
                self.is_connected = True
                self.calls = []
                self.values = {"CamCameraState": 0x0021}

            def startup(self):
                return True

            def shutdown(self):
                return None

            def __getitem__(self, key):
                return self.values[key]

            def cam_set_state(self, *args):
                self.calls.append(("camera_state", *args))
                return -1

            def cam_switch_pos(self, *args):
                self.calls.append(("pos", *args))
                return -1

            def cam_switch_num(self, *args):
                self.calls.append(("num", *args))
                return -1

        self.fake_sdk = FakeSDK
        self.gateway = IRacingGateway(sdk_factory=FakeSDK, irsdk_module=FakeModule)
        self.gateway.connect()

    def test_leader_camera_masks_negative_csmode(self):
        self.gateway.set_leader_camera(2, 3)
        self.assertIn(("pos", 0xFFFE, 2, 3), self.fake_sdk.latest.calls)

    def test_auto_shot_toggle_preserves_other_camera_state_bits(self):
        self.gateway.set_auto_shot(True)
        self.gateway.set_auto_shot(False)

        self.assertEqual(
            [("camera_state", 0x0031), ("camera_state", 0x0021)],
            [call for call in self.fake_sdk.latest.calls if call[0] == "camera_state"],
        )

    def test_camera_state_and_car_camera_restore_paths(self):
        self.fake_sdk.latest.values["DriverInfo"] = {
            "Drivers": [
                {"CarIdx": 5, "CarNumberRaw": 42, "UserName": "Driver"},
            ]
        }
        self.gateway.set_camera_state(0x1234)
        self.gateway.set_car_camera(5, 2, 1)
        self.gateway.set_car_camera(None, 2, 1)

        calls = self.fake_sdk.latest.calls
        self.assertIn(("camera_state", 0x1234), calls)
        self.assertIn(("num", 42, 2, 1), calls)
        self.assertIn(("num", 0, 2, 1), calls)

    def test_car_number_string_wins_over_raw_number_for_broadcast(self):
        self.fake_sdk.latest.values["DriverInfo"] = {
            "Drivers": [
                {"CarIdx": 5, "CarNumber": "042", "CarNumberRaw": 3042},
            ]
        }

        self.gateway.set_car_camera(5, 2, 1)

        calls = self.fake_sdk.latest.calls
        self.assertIn(("num", "042", 2, 1), calls)
        self.assertNotIn(("num", 3042, 2, 1), calls)

    def test_raw_number_is_used_only_without_a_usable_car_number(self):
        self.fake_sdk.latest.values["DriverInfo"] = {
            "Drivers": [
                {"CarIdx": 5, "CarNumberRaw": 42},
                {"CarIdx": 6, "CarNumber": "", "CarNumberRaw": 43},
                {"CarIdx": 7, "CarNumber": "not-a-number", "CarNumberRaw": 44},
            ]
        }

        for car_idx in (5, 6, 7):
            self.gateway.set_car_camera(car_idx, 2, 1)

        calls = self.fake_sdk.latest.calls
        self.assertIn(("num", 42, 2, 1), calls)
        self.assertIn(("num", 43, 2, 1), calls)
        self.assertIn(("num", 44, 2, 1), calls)

    def test_unresolved_car_numbers_never_broadcast_a_no_car_switch(self):
        self.fake_sdk.latest.values["DriverInfo"] = {
            "Drivers": [
                {"CarIdx": 5, "CarNumberRaw": 0},
                {"CarIdx": 6, "CarNumber": "ABC"},
                {"CarIdx": 7, "CarNumber": None},
            ]
        }

        for car_idx in (5, 6, 7, 99):
            self.assertIs(False, self.gateway.set_car_camera(car_idx, 2, 1))

        self.assertEqual([], [call for call in self.fake_sdk.latest.calls if call[0] == "num"])

    def test_unresolved_number_falls_back_to_incident_camera(self):
        self.fake_sdk.latest.values["DriverInfo"] = {
            "Drivers": [{"CarIdx": 5, "CarNumber": "ABC"}]
        }

        self.gateway.set_auto_shot_camera(2, 1, car_idx=5)

        calls = self.fake_sdk.latest.calls
        self.assertNotIn(("num", "ABC", 2, 1), calls)
        self.assertIn(("pos", 0xFFFD, 2, 1), calls)

    def test_rejected_camera_command_raises_connection_error(self):
        self.fake_sdk.latest.cam_switch_pos = lambda *args: 0
        with self.assertRaises(IRacingConnectionError):
            self.gateway.set_leader_camera()


if __name__ == "__main__":
    unittest.main()
