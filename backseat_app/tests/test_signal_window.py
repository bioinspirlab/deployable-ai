import os
import sys
import unittest
from types import SimpleNamespace

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

from backseat_app.processing import BackseatProcessor, accumulate_counts, take_and_clear  # noqa: E402


class TestAccumulateCounts(unittest.TestCase):
    def test_adds_into_accumulator_in_place(self):
        accum = {}
        accumulate_counts(accum, {'Apolemia': 1})
        accumulate_counts(accum, {'Apolemia': 2, 'nectosome': 1})
        self.assertEqual(accum, {'Apolemia': 3, 'nectosome': 1})

    def test_empty_frame_is_noop(self):
        accum = {'Apolemia': 4}
        accumulate_counts(accum, {})
        self.assertEqual(accum, {'Apolemia': 4})

    def test_returns_same_dict(self):
        accum = {}
        self.assertIs(accumulate_counts(accum, {'x': 1}), accum)


class TestTakeAndClear(unittest.TestCase):
    def test_returns_snapshot_and_clears(self):
        accum = {'Apolemia': 5, 'nectosome': 2}
        snap = take_and_clear(accum)
        self.assertEqual(snap, {'Apolemia': 5, 'nectosome': 2})
        self.assertEqual(accum, {})  # drained

    def test_snapshot_is_independent_of_later_accumulation(self):
        accum = {'Apolemia': 3}
        snap = take_and_clear(accum)
        accumulate_counts(accum, {'Apolemia': 9})  # next window
        self.assertEqual(snap, {'Apolemia': 3})     # snapshot unchanged
        self.assertEqual(accum, {'Apolemia': 9})

    def test_empty_accumulator(self):
        accum = {}
        self.assertEqual(take_and_clear(accum), {})
        self.assertEqual(accum, {})


class TestIntervalAccumulation(unittest.TestCase):
    """The full per-tick contract: accumulate sparse frames, drain each tick."""

    def test_sparse_frames_sum_then_reset_each_tick(self):
        accum = {}
        # tick 1: three frames, mostly zero, one detection
        for frame in ({}, {'Apolemia': 1}, {}):
            accumulate_counts(accum, frame)
        self.assertEqual(take_and_clear(accum), {'Apolemia': 1})
        # tick 2: fresh window, two detections
        for frame in ({'Apolemia': 1}, {'Apolemia': 1}):
            accumulate_counts(accum, frame)
        self.assertEqual(take_and_clear(accum), {'Apolemia': 2})
        # tick 3: no detections -> empty
        self.assertEqual(take_and_clear(accum), {})


class TestHandleSlateMsg(unittest.TestCase):
    def _processor(self):
        proc = BackseatProcessor.__new__(BackseatProcessor)
        proc.current_depth = 0.0
        proc.lat = 0.0
        proc.lon = 0.0
        proc._last_depth_msg_time = None
        # __new__ skips __init__: set the tick rate-limit it would (tick_hz <= 0 -> off).
        proc.strategy_tick_min_interval = 0.0
        proc._last_strategy_tick_time = 0.0
        proc.calls = []
        proc.handle_vehicle_state = lambda depth, now=None: proc.calls.append((depth, now))
        return proc

    def test_non_depth_slate_does_not_drain_tick(self):
        proc = self._processor()
        msg = SimpleNamespace(epochMillisec=1000)
        proc.decode = lambda data: msg
        proc.get_item_names = lambda decoded: ['latitude', 'longitude']
        proc.get_variable = lambda name, decoded: SimpleNamespace(
            data=[1.0 if name == 'latitude' else 2.0])
        proc.handle_slate_msg('Universal', b'ignored')
        self.assertEqual(proc.calls, [])
        self.assertEqual(proc._last_depth_msg_time, None)

    def test_duplicate_depth_sample_is_processed_once(self):
        proc = self._processor()
        msg = SimpleNamespace(epochMillisec=1234)
        proc.decode = lambda data: msg
        proc.get_item_names = lambda decoded: ['depth', 'latitude']
        proc.get_variable = lambda name, decoded: SimpleNamespace(
            data=[42.0 if name == 'depth' else 1.0])

        proc.handle_slate_msg('Universal', b'ignored')
        proc.handle_slate_msg('_', b'ignored')

        # One tick, carrying the frontseat's slate time (epochMillisec / 1000).
        self.assertEqual(proc.calls, [(42.0, 1.234)])
        self.assertEqual(proc._last_depth_msg_time, 1.234)


if __name__ == '__main__':
    unittest.main()
