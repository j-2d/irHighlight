"""Direct seam tests for SDKScanner.run() end-of-tape handling.

Fakes enter through each worker's ``gateway_factory`` constructor argument;
nothing in ``app.core.sdk_client`` is patched and the only sleeps are the
scanner's own short poll interval (``poll_hz`` is raised for these tests).
"""

import unittest

from app.core.models import ReplayState, TelemetrySample
from app.core.sdk_client import IRacingGateway, SDKScanner, TelemetryHintScanner


POLL_HZ = 200


def sample(frame, frame_end, session_num=4):
    """Build a telemetry sample with only the fields the scanner reads set."""

    return TelemetrySample(
        replay_time=frame / 60.0,
        frame=frame,
        frame_end=frame_end,
        player_car_idx=0,
        player_incidents=0,
        player_track_surface=0,
        speed_mps=0.0,
        yaw_rate=0.0,
        lat_accel=0.0,
        long_accel=0.0,
        car_track_surfaces=[],
        car_lap_dist_pct=[],
        replay_session_num=session_num,
        is_replay_playing=True,
        replay_tape_id="tape-test",
    )


class FakeTapeGateway:
    """Gateway double: instant seek/hop, canned telemetry tape, no real waits."""

    TOTAL_FRAMES = 45_240

    def __init__(self, samples, *, frame=0, session_num=0, frame_end=None,
                 hop_sessions=None):
        self.samples = list(samples)
        self.frame = frame
        self.session_num = session_num
        self.frame_end = self.TOTAL_FRAMES - frame if frame_end is None else frame_end
        self.playing = False
        self.closed = False
        self.hop_sessions = list(
            hop_sessions
            if hop_sessions is not None
            else [(1, 100), (2, 200), (3, 300), (4, 45_000)]
        )
        self._hop_index = 0
        self._sample_index = 0
        self.seeks = []
        self.hops = 0

    @property
    def is_connected(self):
        return True

    def connect(self):
        return None

    def close(self):
        self.closed = True

    def replay_state(self):
        return ReplayState(
            frame=self.frame,
            frame_end=max(0, self.frame_end),
            session_time=self.frame / 60.0,
            session_num=self.session_num,
            is_playing=self.playing,
            tape_id="tape-test",
        )

    def pause(self):
        self.playing = False

    def play(self, speed=1):
        self.playing = True

    def seek_absolute_frame(self, frame):
        self.seeks.append(int(frame))
        self.frame = max(0, int(frame))
        self.session_num = 0 if self.frame == 0 else 4
        self.frame_end = max(0, self.TOTAL_FRAMES - self.frame)

    def next_session(self):
        self.hops += 1
        if self._hop_index < len(self.hop_sessions):
            self.session_num, self.frame = self.hop_sessions[self._hop_index]
            self._hop_index += 1
        else:
            # Keep moving so the hop loop stays fast even when it cannot land.
            self.frame += 1
        self.frame_end = max(0, self.TOTAL_FRAMES - self.frame)

    def telemetry_sample(self):
        item = self.samples[min(self._sample_index, len(self.samples) - 1)]
        self._sample_index += 1
        return item


class StuckHopGateway(FakeTapeGateway):
    """next_session keeps advancing but never reaches the selected session."""

    def next_session(self):
        self.hops += 1
        self.frame += 10


def collect(scanner):
    """Connect recorders to the scanner's public signals before a run."""

    events = []
    samples = []
    statuses = []
    errors = []

    def record_sample(item):
        samples.append(item)
        events.append(("sample", item))

    scanner.sample_ready.connect(record_sample)
    scanner.status.connect(lambda text: (statuses.append(text), events.append(("status", text))))
    scanner.error.connect(errors.append)
    scanner.finished_scan.connect(lambda: events.append(("finished", None)))
    return events, samples, statuses, errors


class SDKScannerSeamTests(unittest.TestCase):
    def test_late_session_s4_stops_only_on_consecutive_zero_frame_end(self):
        # frame_end is frames REMAINING. At S4 frame 45000 there are 240 left;
        # the old `frame >= frame_end - 1` guard stopped on the very first poll.
        # Pre-terminal readings stay above 1 so only the two zero polls can end
        # the scan (a reading of 1 is terminal too, covered by a separate test).
        tape = [
            sample(45_000, 240),
            sample(45_001, 239),
            sample(45_002, 238),
            sample(45_003, 237),
            sample(45_237, 3),
            sample(45_238, 2),
            sample(45_239, 0),  # first zero: must not end the scan
            sample(45_240, 0),  # second consecutive zero: end of replay
        ]
        gateway = FakeTapeGateway(tape, frame=45_000, session_num=4, frame_end=240)
        scanner = TelemetryHintScanner(
            poll_hz=POLL_HZ, gateway_factory=lambda: gateway, selected_session_nums={4}
        )
        events, samples, statuses, errors = collect(scanner)

        scanner.run()

        self.assertEqual([], errors)
        self.assertTrue(gateway.closed)
        self.assertEqual(4, gateway.hops)
        self.assertTrue(any("Starting telemetry scan at session S4." in line for line in statuses))
        self.assertEqual(8, len(samples))
        self.assertEqual([4] * 8, [item.replay_session_num for item in samples])

        end_indexes = [
            index for index, event in enumerate(events)
            if event[0] == "status" and event[1] == "Reached end of replay."
        ]
        self.assertEqual(1, len(end_indexes))
        before_end = events[:end_indexes[0]]
        self.assertEqual(8, len([event for event in before_end if event[0] == "sample"]))
        self.assertEqual(
            2,
            len([
                event for event in before_end
                if event[0] == "sample" and event[1].frame_end == 0
            ]),
        )
        self.assertFalse(
            any(event[0] == "status" and "Reached end of replay." in event[1]
                for event in before_end)
        )

    def test_late_session_s4_stops_only_on_consecutive_one_frame_end(self):
        # iRacing can report ReplayFrameNumEnd == 1 at the terminal/live-edge
        # frame, so 1 is terminal just like 0. Every pre-terminal reading stays
        # above 1 so the guard cannot fire before the two consecutive 1 polls.
        tape = [
            sample(45_000, 240),
            sample(45_001, 239),
            sample(45_002, 238),
            sample(45_003, 237),
            sample(45_237, 3),
            sample(45_238, 2),
            sample(45_239, 1),  # first 1: must not end the scan
            sample(45_240, 1),  # second consecutive 1: end of replay
        ]
        gateway = FakeTapeGateway(tape, frame=45_000, session_num=4, frame_end=240)
        scanner = TelemetryHintScanner(
            poll_hz=POLL_HZ, gateway_factory=lambda: gateway, selected_session_nums={4}
        )
        events, samples, statuses, errors = collect(scanner)

        scanner.run()

        self.assertEqual([], errors)
        self.assertTrue(gateway.closed)
        self.assertEqual(4, gateway.hops)
        self.assertTrue(any("Starting telemetry scan at session S4." in line for line in statuses))
        self.assertEqual(8, len(samples))
        self.assertEqual([4] * 8, [item.replay_session_num for item in samples])

        end_indexes = [
            index for index, event in enumerate(events)
            if event[0] == "status" and event[1] == "Reached end of replay."
        ]
        self.assertEqual(1, len(end_indexes))
        before_end = events[:end_indexes[0]]
        self.assertEqual(8, len([event for event in before_end if event[0] == "sample"]))
        self.assertEqual(
            2,
            len([
                event for event in before_end
                if event[0] == "sample" and event[1].frame_end == 1
            ]),
        )
        self.assertFalse(
            any(event[0] == "status" and "Reached end of replay." in event[1]
                for event in before_end)
        )

    def test_long_tape_from_frame_zero_does_not_stop_at_the_midpoint(self):
        # With 1000 frames left, the old guard fired at frame 500 (500 >= 499).
        tape = [
            sample(0, 1000, 0),
            sample(1, 999, 0),
            sample(499, 501, 0),
            sample(500, 500, 0),
            sample(501, 499, 0),
        ]
        gateway = FakeTapeGateway(tape, frame=0, session_num=0, frame_end=1000)
        scanner = SDKScanner(poll_hz=POLL_HZ, gateway_factory=lambda: gateway)

        events, samples, statuses, errors = collect(scanner)
        scanner.sample_ready.connect(
            lambda item: scanner.stop() if item.frame >= 501 else None
        )

        scanner.run()

        self.assertEqual([], errors)
        self.assertIn(500, [item.frame for item in samples])
        self.assertIn(501, [item.frame for item in samples])
        self.assertNotIn("Reached end of replay.", statuses)
        self.assertEqual(1, len([event for event in events if event[0] == "finished"]))

    def test_one_transient_zero_frame_end_does_not_end_the_scan(self):
        tape = [
            sample(100, 10, 0),
            sample(101, 9, 0),
            sample(102, 0, 0),
            sample(103, 8, 0),
            sample(104, 7, 0),
        ]
        gateway = FakeTapeGateway(tape, frame=100, session_num=0, frame_end=10)
        scanner = SDKScanner(poll_hz=POLL_HZ, gateway_factory=lambda: gateway)

        events, samples, statuses, errors = collect(scanner)
        scanner.sample_ready.connect(
            lambda item: scanner.stop() if item.frame >= 104 else None
        )

        scanner.run()

        self.assertEqual([], errors)
        self.assertEqual(5, len(samples))
        self.assertEqual(0, [item.frame_end for item in samples][2])
        self.assertNotIn("Reached end of replay.", statuses)
        self.assertEqual(1, len([event for event in events if event[0] == "finished"]))

    def test_selected_sessions_filter_samples_but_not_status(self):
        tape = [
            sample(0, 100, 0),
            sample(1, 99, 4),
            sample(2, 98, 3),
            sample(3, 97, 4),
            sample(4, 96, 5),
        ]
        gateway = FakeTapeGateway(tape, frame=0, session_num=0, frame_end=100)
        scanner = SDKScanner(
            poll_hz=POLL_HZ,
            gateway_factory=lambda: gateway,
            selected_session_nums={4},
        )

        events, samples, statuses, errors = collect(scanner)
        # Stop after the two samples that survive the filter; the unselected
        # frames never reach sample_ready, so they cannot drive the stop.
        def stop_after_two(item):
            if len(samples) >= 2:
                scanner.stop()

        scanner.sample_ready.connect(stop_after_two)

        scanner.run()

        self.assertEqual([], errors)
        self.assertEqual([1, 3], [item.frame for item in samples])
        self.assertEqual([4, 4], [item.replay_session_num for item in samples])
        self.assertIn("Sampling replay telemetry for selected sessions…", statuses)
        self.assertNotIn("Reached end of replay.", statuses)
        self.assertEqual(1, len([event for event in events if event[0] == "finished"]))

    def test_hop_failure_explains_filter_and_keeps_scanning(self):
        tape = [
            sample(640, 100, 0),
            sample(641, 99, 4),
        ]
        gateway = StuckHopGateway(tape, frame=45_000, session_num=4, frame_end=240)
        scanner = TelemetryHintScanner(
            poll_hz=POLL_HZ, gateway_factory=lambda: gateway, selected_session_nums={4}
        )
        events, samples, statuses, errors = collect(scanner)
        scanner.sample_ready.connect(
            lambda item: scanner.stop() if item.frame >= 641 else None
        )

        scanner.run()

        self.assertEqual([], errors)
        hop_failure = [
            line for line in statuses if "first selected session" in line.lower()
        ]
        self.assertEqual(1, len(hop_failure))
        lowered = hop_failure[0].lower()
        self.assertIn("unselected sessions will be ignored", lowered)
        self.assertIn("current replay position", lowered)
        self.assertIn("session filter", lowered)
        # The failure is a warning, not an abort: the selected session is still
        # sampled from wherever the replay ended up.
        self.assertEqual([4], [item.replay_session_num for item in samples])
        self.assertEqual(1, len([event for event in events if event[0] == "finished"]))


class NextSessionConstantTests(unittest.TestCase):
    def test_next_session_falls_back_to_sdk_enum_value_three(self):
        # A module without RpySrchMode simulates an older pyirsdk; the fallback
        # must be next_session (3), never next_frame (7).
        class EmptyModule:
            pass

        class RecordingSDK:
            def __init__(self):
                self.is_connected = True
                self.calls = []

            def startup(self):
                return None

            def shutdown(self):
                return None

            def replay_search(self, *args):
                self.calls.append(("search",) + args)
                return -1

        sdk = RecordingSDK()
        gateway = IRacingGateway(
            sdk_factory=lambda: sdk, irsdk_module=EmptyModule
        )
        gateway.connect()

        gateway.next_session()
        self.assertIn(("search", 3), sdk.calls)


if __name__ == "__main__":
    unittest.main()
