import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.core import sdk_client
from app.core.event_identity import SESSION_TAPE_ID
from app.core.models import Incident, ReplayState
from app.core.sdk_client import IRacingConnectionError


class FakeClock:
    """Monotonic clock whose sleep advances time without blocking the test."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


def fake_replay_state(frame=0, frame_end=600, *, session_num=0, is_playing=False):
    return ReplayState(
        frame=frame,
        frame_end=frame_end,
        session_time=frame / 60.0,
        session_num=session_num,
        is_playing=is_playing,
    )


class FakePreflightGateway:
    """Small gateway double for PreflightWorker's checked/error paths."""

    def __init__(self, *, fail=False, replay_loaded=True, enabled=True, active=False,
                 camera_groups=None):
        self.fail = fail
        self.replay_loaded = replay_loaded
        self.enabled = enabled
        self.active = active
        self.groups = list(camera_groups or [])
        self.closed = False

    def connect(self):
        if self.fail:
            raise IRacingConnectionError("SDK unavailable")

    def close(self):
        self.closed = True

    def replay_state(self):
        if self.replay_loaded:
            return fake_replay_state(frame=60, frame_end=540)
        return fake_replay_state(frame=0, frame_end=0)

    def vidcap_enabled(self):
        return self.enabled

    def vidcap_active(self):
        return self.active

    def camera_groups(self):
        return self.groups


class IRacingGatewayTests(unittest.TestCase):
    def setUp(self):
        from app.core.sdk_client import IRacingGateway

        class RpyPosMode:
            begin = 0
            current = 1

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
        self.fake_module = FakeModule
        self.gateway = IRacingGateway(sdk_factory=FakeSDK, irsdk_module=FakeModule)

    def test_current_position_seek_uses_current_mode(self):
        self.gateway.connect()
        with patch.object(self.gateway, "_constant", wraps=self.gateway._constant) as constant:
            self.gateway.seek_relative_frame(1)

        constant.assert_any_call("RpyPosMode", "current", 1)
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
        self.assertEqual(
            [
                {"num": 0, "session_type": "Practice", "session_name": "", "label": "Practice (S0)"},
                {"num": 1, "session_type": "Lone Qualify", "session_name": "", "label": "Lone Qualify (S1)"},
                {"num": 2, "session_type": "Race", "session_name": "", "label": "Race (S2)"},
            ],
            self.gateway.session_options(),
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

    def test_connect_failure_and_disconnected_sdk_raise(self):
        class FailingSDK(self.fake_sdk):
            def startup(self):
                raise RuntimeError("no shared memory file")

        failing = sdk_client.IRacingGateway(
            sdk_factory=FailingSDK, irsdk_module=self.fake_module
        )
        with self.assertRaisesRegex(IRacingConnectionError, "Could not start"):
            failing.connect()
        self.assertFalse(failing.is_connected)

        class DisconnectedSDK(self.fake_sdk):
            def __init__(self):
                super().__init__()
                self.is_connected = False

        disconnected = sdk_client.IRacingGateway(
            sdk_factory=DisconnectedSDK, irsdk_module=self.fake_module
        )
        with self.assertRaisesRegex(IRacingConnectionError, "shared memory"):
            disconnected.connect()
        self.assertFalse(disconnected.is_connected)

    def test_command_rejects_zero_return_and_missing_methods(self):
        self.gateway.connect()
        self.fake_sdk.latest.replay_set_play_position = lambda *args: 0
        with self.assertRaisesRegex(IRacingConnectionError, "rejected replay_set_play_position"):
            self.gateway.seek_absolute_frame(10)

        class NoSeekSDK(self.fake_sdk):
            replay_set_play_position = None

        missing = sdk_client.IRacingGateway(
            sdk_factory=NoSeekSDK, irsdk_module=self.fake_module
        )
        missing.connect()
        with self.assertRaisesRegex(IRacingConnectionError, "does not provide"):
            missing.seek_absolute_frame(10)

        self.gateway._ir = None
        with self.assertRaisesRegex(IRacingConnectionError, "not connected"):
            self.gateway.seek_absolute_frame(10)

    def test_malformed_telemetry_arrays_are_ignored(self):
        self.gateway.connect()
        self.fake_sdk.latest.values["CarIdxTrackSurface"] = "not an array"
        self.fake_sdk.latest.values["CarIdxLapDistPct"] = [0.1, "bad", 0.3]
        self.fake_sdk.latest.values["PlayerCarIdx"] = 4

        sample = self.gateway.telemetry_sample()

        self.assertEqual([], sample.car_track_surfaces)
        self.assertEqual([], sample.car_lap_dist_pct)
        self.assertEqual(120, sample.frame)
        self.assertEqual(4, sample.player_car_idx)

    def test_replay_tape_id_fingerprints_metadata_and_falls_back(self):
        self.gateway.connect()
        sdk = self.fake_sdk.latest
        sdk.values["WeekendInfo"] = {
            "TrackDisplayName": "Road America", "TrackConfigName": "Full Course",
        }
        sdk.values["SessionInfo"] = {
            "Sessions": [{"SessionNum": 0, "SessionType": "Race", "SessionName": "Race"}],
        }

        first = self.gateway.replay_state().tape_id
        self.assertEqual(first, self.gateway.replay_state().tape_id)
        self.assertEqual(first, self.gateway.telemetry_sample().replay_tape_id)
        sdk.values["WeekendInfo"]["TrackDisplayName"] = "Other Track"
        self.assertNotEqual(first, self.gateway.replay_state().tape_id)

        class EmptySDK(self.fake_sdk):
            def __init__(self):
                self.is_connected = True
                self.values = {}

        empty = sdk_client.IRacingGateway(
            sdk_factory=EmptySDK, irsdk_module=self.fake_module
        )
        empty.connect()
        self.assertEqual(SESSION_TAPE_ID, empty.replay_state().tape_id)


class WaitForFrameTests(unittest.TestCase):
    def test_timeout_returns_none_without_a_stop_request(self):
        gateway = SimpleNamespace(replay_state=lambda: fake_replay_state(frame=0))
        clock = FakeClock()

        with patch.object(sdk_client, "time", clock):
            result = sdk_client.wait_for_frame(gateway, 60, timeout=0.2)

        self.assertIsNone(result)
        self.assertGreaterEqual(clock.now, 0.2)

    def test_stop_callback_cancels_before_polling(self):
        polls = []

        class Gateway:
            def replay_state(self):
                polls.append("poll")
                return fake_replay_state(frame=0)

        with patch.object(sdk_client, "time", FakeClock()):
            result = sdk_client.wait_for_frame(
                Gateway(), 60, timeout=1.0, stop_requested=lambda: True
            )

        self.assertIsNone(result)
        self.assertEqual([], polls)


class ReplayJumpWorkerTests(unittest.TestCase):
    @staticmethod
    def _incident():
        return Incident(time=1.0, kind="marker", severity="Official",
                        description="test", frame=60)

    def test_success_emits_done_and_applies_the_auto_camera(self):
        from app.core.sdk_client import ReplayJumpWorker

        class Gateway:
            def __init__(self):
                self.calls = []
                self.closed = False

            def connect(self):
                self.calls.append(("connect",))

            def close(self):
                self.closed = True

            def replay_state(self):
                return fake_replay_state(frame=60)

            def pause(self):
                self.calls.append(("pause",))

            def seek_absolute_frame(self, frame):
                self.calls.append(("seek", frame))

            def set_auto_shot_camera(self, group, camera, car_idx=None):
                self.calls.append(("auto", group, camera, car_idx))

            def set_incident_camera(self, group, camera):
                self.calls.append(("camera", group, camera))

        gateways = []

        def factory():
            gateway = Gateway()
            gateways.append(gateway)
            return gateway

        worker = ReplayJumpWorker(self._incident(), gateway_factory=factory)
        statuses = []
        done = []
        errors = []
        worker.status.connect(statuses.append)
        worker.done.connect(done.append)
        worker.error.connect(errors.append)

        worker.run()

        self.assertEqual([], errors)
        self.assertEqual(1, len(done))
        self.assertEqual(60, done[0].frame)
        self.assertTrue(any("Seeking to frame 60" in line for line in statuses))
        self.assertIn(("seek", 60), gateways[0].calls)
        self.assertIn(("auto", 1, 0, None), gateways[0].calls)
        self.assertTrue(gateways[0].closed)

    def test_timeout_emits_an_error_not_done(self):
        from app.core.sdk_client import ReplayJumpWorker

        class Gateway:
            def __init__(self):
                self.closed = False

            def connect(self):
                return None

            def close(self):
                self.closed = True

            def replay_state(self):
                return fake_replay_state(frame=0)

            def pause(self):
                return None

            def seek_absolute_frame(self, frame):
                return None

        gateways = []

        def factory():
            gateway = Gateway()
            gateways.append(gateway)
            return gateway

        worker = ReplayJumpWorker(self._incident(), gateway_factory=factory)
        done = []
        errors = []
        worker.done.connect(done.append)
        worker.error.connect(errors.append)

        with patch.object(sdk_client, "time", FakeClock()):
            worker.run()

        self.assertEqual([], done)
        self.assertEqual(1, len(errors))
        self.assertIn("Timed out", errors[0])
        self.assertTrue(gateways[0].closed)

    def test_connection_error_is_reported_without_done(self):
        from app.core.sdk_client import ReplayJumpWorker

        class Gateway:
            def __init__(self):
                self.closed = False

            def connect(self):
                raise IRacingConnectionError("no replay session")

            def close(self):
                self.closed = True

        gateway = Gateway()
        worker = ReplayJumpWorker(self._incident(), gateway_factory=lambda: gateway)
        done = []
        errors = []
        worker.done.connect(done.append)
        worker.error.connect(errors.append)

        worker.run()

        self.assertEqual([], done)
        self.assertEqual(["no replay session"], errors)
        self.assertTrue(gateway.closed)

    def test_auto_camera_failure_falls_back_to_the_incident_camera(self):
        from app.core.sdk_client import ReplayJumpWorker

        class Gateway:
            def __init__(self):
                self.calls = []

            def connect(self):
                return None

            def close(self):
                return None

            def replay_state(self):
                return fake_replay_state(frame=60)

            def pause(self):
                return None

            def seek_absolute_frame(self, frame):
                return None

            def set_auto_shot_camera(self, group, camera, car_idx=None):
                raise IRacingConnectionError("auto-shot unsupported")

            def set_car_camera(self, car_idx, group, camera):
                self.calls.append(("car", car_idx, group, camera))

        gateways = []

        def factory():
            gateway = Gateway()
            gateways.append(gateway)
            return gateway

        worker = ReplayJumpWorker(self._incident(), gateway_factory=factory)
        statuses = []
        errors = []
        worker.status.connect(statuses.append)
        worker.error.connect(errors.append)

        worker.run()

        self.assertEqual([], errors)
        self.assertEqual([("car", None, 1, 0)], gateways[0].calls)
        self.assertTrue(any("auto-shot camera was unavailable" in line.lower()
                            for line in statuses))

    def test_stop_is_passed_to_frame_wait_and_cancels_quietly(self):
        from app.core.sdk_client import ReplayJumpWorker

        class Gateway:
            def connect(self):
                return None

            def close(self):
                return None

            def replay_state(self):
                return fake_replay_state(frame=0)

            def pause(self):
                return None

            def seek_absolute_frame(self, frame):
                return None

        def fake_wait(gateway, target_frame, *, timeout=10.0, tolerance=2, stop_requested=None):
            holder["stop"] = stop_requested
            # A cancelled wait yields no state; it must not be reported as a timeout.
            return None

        holder: dict = {}
        worker = ReplayJumpWorker(self._incident(), gateway_factory=Gateway)
        errors = []
        worker.error.connect(errors.append)
        worker.stop()
        with patch.object(sdk_client, "wait_for_frame", fake_wait):
            worker.run()

        self.assertTrue(callable(holder.get("stop")))
        self.assertTrue(holder["stop"]())
        self.assertEqual([], errors)


class PreflightWorkerTests(unittest.TestCase):
    def test_checked_signal_reports_a_complete_preflight(self):
        camera_groups = [{"group_num": 1, "name": "TV1"}]
        gateway = FakePreflightGateway(camera_groups=camera_groups)
        with tempfile.TemporaryDirectory() as temporary:
            worker = sdk_client.PreflightWorker(
                video_dir=temporary, gateway_factory=lambda: gateway
            )
            statuses = []
            checked = []
            errors = []
            worker.status.connect(statuses.append)
            worker.checked.connect(checked.append)
            worker.error.connect(errors.append)

            with patch.object(sdk_client.shutil, "which", return_value="ffmpeg"), \
                    patch.object(sdk_client.shutil, "disk_usage",
                                 return_value=SimpleNamespace(free=10 * 1024 ** 3)):
                worker.run()

        self.assertEqual([], errors)
        self.assertEqual(1, len(checked))
        report = checked[0]
        self.assertEqual({
            "connected": True,
            "replay_loaded": True,
            "frame": 60,
            "total_frames": 600,
            "session_num": 0,
            "track_name": "",
            "video_dir": temporary,
            "video_dir_exists": True,
            "free_bytes": 10 * 1024 ** 3,
            "ffmpeg_available": True,
            "vidcap_enabled": True,
            "vidcap_active": False,
            "camera_groups": camera_groups,
            "sessions": [],
        }, report)
        self.assertTrue(any("Replay at frame 60" in line for line in statuses))
        self.assertTrue(any("Available disk space" in line for line in statuses))
        self.assertTrue(gateway.closed)

    def test_connect_failure_emits_error_instead_of_checked(self):
        gateway = FakePreflightGateway(fail=True)
        worker = sdk_client.PreflightWorker(
            video_dir=str(Path.home()), gateway_factory=lambda: gateway
        )
        statuses = []
        checked = []
        errors = []
        worker.status.connect(statuses.append)
        worker.checked.connect(checked.append)
        worker.error.connect(errors.append)

        worker.run()

        self.assertEqual(["SDK unavailable"], errors)
        self.assertEqual([], checked)
        self.assertEqual([], statuses)
        self.assertTrue(gateway.closed)


class SeekWaitHelperTests(unittest.TestCase):
    class PauseGateway:
        def __init__(self, playing: bool):
            self.playing = playing
            self.pause_calls = 0

        def replay_state(self) -> ReplayState:
            return fake_replay_state(120, is_playing=self.playing)

        def pause(self) -> None:
            self.pause_calls += 1
            self.playing = False

    class FrameGateway:
        def __init__(self, frames):
            self.frames = list(frames)
            self.polls = 0

        def replay_state(self) -> ReplayState:
            frame = self.frames[min(self.polls, len(self.frames) - 1)]
            self.polls += 1
            return fake_replay_state(frame)

    def test_wait_until_paused_returns_immediately_without_pausing(self):
        gateway = self.PauseGateway(playing=False)

        state = sdk_client.wait_until_paused(gateway, timeout=0.05)

        self.assertIsNotNone(state)
        self.assertFalse(state.is_playing)
        self.assertEqual(0, gateway.pause_calls)

    def test_wait_until_paused_pauses_and_verifies_the_state(self):
        gateway = self.PauseGateway(playing=True)

        state = sdk_client.wait_until_paused(gateway, timeout=0.2)

        self.assertEqual(1, gateway.pause_calls)
        self.assertIsNotNone(state)
        self.assertFalse(state.is_playing)

    def test_wait_for_seek_accepts_exact_landing(self):
        gateway = self.FrameGateway([600])

        state = sdk_client.wait_for_seek(gateway, 600, timeout=0.2)

        self.assertIsNotNone(state)
        self.assertEqual(600, state.frame)

    def test_wait_for_seek_accepts_stable_nearby_landing_after_settle(self):
        gateway = self.FrameGateway([620])

        state = sdk_client.wait_for_seek(
            gateway, 600, timeout=0.3, settle_seconds=0.05
        )

        self.assertIsNotNone(state)
        self.assertEqual(620, state.frame)
        self.assertGreater(gateway.polls, 1)

    def test_wait_for_seek_does_not_accept_a_transient_nearby_frame(self):
        gateway = self.FrameGateway([620, 600])

        state = sdk_client.wait_for_seek(
            gateway, 600, timeout=0.4, settle_seconds=0.2
        )

        self.assertIsNotNone(state)
        self.assertEqual(600, state.frame)

    def test_wait_for_seek_does_not_accept_a_stable_frame_behind_target(self):
        gateway = self.FrameGateway([580])

        state = sdk_client.wait_for_seek(
            gateway, 600, timeout=0.15, settle_seconds=0.05
        )

        self.assertIsNone(state)

    def test_wait_for_seek_honours_cancellation(self):
        gateway = self.FrameGateway([600])

        state = sdk_client.wait_for_seek(
            gateway, 600, timeout=0.2, stop_requested=lambda: True
        )

        self.assertIsNone(state)
        self.assertEqual(0, gateway.polls)


if __name__ == "__main__":
    unittest.main()
