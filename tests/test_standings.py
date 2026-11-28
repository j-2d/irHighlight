import unittest

from app.core.standings import StandingsSampler


class ValueGateway:
    """Minimal gateway exposing telemetry through value()."""

    def __init__(self, positions, frame=0, session_time=0.0, pct=None, laps=None):
        self.values = {
            "CarIdxPosition": positions,
            "CarIdxLapDistPct": pct or [0.0] * len(positions),
            "CarIdxLap": laps or [0] * len(positions),
            "CarIdxLapCompleted": [0] * len(positions),
            "ReplayFrameNum": frame,
            "ReplaySessionTime": session_time,
        }

    def value(self, key, default=None):
        return self.values.get(key, default)


class ScriptedGateway(ValueGateway):
    """Advance frame/time and swap position arrays on every poll."""

    def __init__(self, sequence, frame=0):
        super().__init__(sequence[0], frame=frame)
        self.sequence = sequence
        self.index = 0

    def value(self, key, default=None):
        if key == "CarIdxPosition":
            return self.sequence[min(self.index, len(self.sequence) - 1)]
        if key == "ReplayFrameNum":
            return self.values["ReplayFrameNum"] + self.index * 60
        if key == "ReplaySessionTime":
            return self.values["ReplaySessionTime"] + self.index
        return super().value(key, default)

    def next(self):
        self.index += 1


NAMES = {1: "Alice", 2: "Bob", 3: "Carol"}


class StandingsSamplerTests(unittest.TestCase):
    def test_snapshot_skips_zero_positions_and_unknown_names(self):
        gateway = ValueGateway([0, 2, 1, 3], frame=600, pct=[0, 0.8, 0.9, 0.7])
        sampler = StandingsSampler()

        snapshot = sampler.sample(gateway, NAMES, frame_offset=500)

        self.assertIsNotNone(snapshot)
        self.assertEqual(100, snapshot.frame)
        self.assertEqual(["Bob", "Alice", "Carol"], [row.driver_name for row in snapshot.rows])
        self.assertEqual([1, 2, 3], [row.position for row in snapshot.rows])

    def test_snapshot_without_usable_rows_is_none(self):
        gateway = ValueGateway([0, 1])
        sampler = StandingsSampler()
        self.assertIsNone(sampler.sample(gateway, {}))
        self.assertIsNone(sampler.sample(gateway, {0: "Unknown"}))

    def test_lead_change_requires_two_identical_readings(self):
        gateway = ScriptedGateway([[0, 1, 3], [0, 1, 3], [0, 3, 1], [0, 1, 3],
                                   [0, 1, 3], [0, 3, 1], [0, 3, 1]])
        sampler = StandingsSampler()
        changes = []

        for _ in range(len(gateway.sequence)):
            snapshot = sampler.sample(gateway, NAMES)
            change = sampler.feed(snapshot)
            if change is not None:
                changes.append(change)
            gateway.next()

        self.assertEqual(1, len(changes))
        self.assertEqual(2, changes[0].new_leader_idx)
        self.assertEqual(1, changes[0].previous_leader_idx)
        # The change was emitted on the second Bob-leading sample (frame 360).
        self.assertEqual(360, changes[0].frame)

    def test_start_finish_crossing_tick_does_not_become_a_lead_change(self):
        # Lap count advances before the distance wraps, briefly swapping P1.
        gateway = ScriptedGateway([[0, 1, 3], [0, 1, 3], [0, 3, 1], [0, 1, 3],
                                   [0, 1, 3], [0, 3, 1], [0, 3, 1]])
        sampler = StandingsSampler()
        changes = []
        for _ in range(len(gateway.sequence)):
            change = sampler.feed(sampler.sample(gateway, NAMES))
            if change is not None:
                changes.append(change)
            gateway.next()
        self.assertEqual(1, len(changes))

    def test_duplicate_lead_changes_are_suppressed_until_leader_changes_back(self):
        gateway = ScriptedGateway([[0, 1, 3], [0, 1, 3], [0, 3, 1], [0, 3, 1],
                                   [0, 3, 1], [0, 1, 3], [0, 1, 3], [0, 3, 1], [0, 3, 1]])
        sampler = StandingsSampler()
        changes = []
        for _ in range(len(gateway.sequence)):
            change = sampler.feed(sampler.sample(gateway, NAMES))
            if change is not None:
                changes.append(change)
            gateway.next()

        self.assertEqual([2, 1, 2], [change.new_leader_idx for change in changes])
        self.assertEqual([1, 2, 1], [change.previous_leader_idx for change in changes])

    def test_top_n_ordering_and_gap_hint(self):
        gateway = ValueGateway([0, 1, 2, 4, 3], pct=[0, 0.9, 0.8, 0.7, 0.6])
        sampler = StandingsSampler()

        snapshot = sampler.sample(gateway, NAMES, max_rows=3)

        self.assertEqual(["Alice", "Bob", "Carol"], [row.driver_name for row in snapshot.rows])
        self.assertEqual(0.0, snapshot.rows[0].gap_seconds)
        self.assertGreater(snapshot.rows[1].gap_seconds, 0.0)


if __name__ == "__main__":
    unittest.main()
