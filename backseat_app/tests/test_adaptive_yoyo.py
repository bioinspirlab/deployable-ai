import os
import sys
import unittest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _repo not in sys.path:
    sys.path.insert(0, _repo)

from backseat_app.sampling_strategies.adaptive_yoyo import AdaptiveYoyoStrategy


def _strategy(min_depth=20.0, max_depth=220.0):
    return AdaptiveYoyoStrategy({'target_priorities': [], 'adaptive_yoyo': {
        'peak_fraction': 0.5, 'min_peak_threshold': 2.0,
        'min_depth_limit': min_depth, 'max_depth_limit': max_depth,
        'pitch_angle': 15.0, 'smoothing_method': 'none'}})


def _flips(strat, samples):
    """Return the number of GoDown changes over (depth, count) samples."""
    prev, n = strat.is_descending, 0
    for depth, count in samples:
        strat.update(depth, count)
        n += strat.is_descending != prev
        prev = strat.is_descending
    return n


class TestTurnGate(unittest.TestCase):
    """Flips wait for a turn measured from depth (frontseat EdgeDetectVsDepth)."""

    def test_hover_flips_once(self):
        # Vehicle wanders +/-1 m and never completes the turn: the edge must not chatter.
        wander = [200.0, 201.0, 199.5, 200.5, 199.0, 201.0]
        bursts = [3, 0, 0, 3, 0, 3]
        samples = [(wander[i % 6], bursts[i % 5]) for i in range(600)]
        self.assertEqual(_flips(_strategy(), samples), 1)

    def test_surface_flips_once(self):
        # At the surface an edge flips to ascent and the top limit would flip straight back.
        self.assertEqual(_flips(_strategy(), [(0.2, (3, 0, 0)[i % 3]) for i in range(300)]), 1)

    def test_depth_glitch_is_not_a_turn(self):
        s = _strategy()
        dive = [(100.0 + 0.26 * t, 3 if t < 20 else 0) for t in range(40)]
        dive[30] = (dive[30][0] - 5.0, 0)
        self.assertEqual(_flips(s, dive), 1)
        self.assertFalse(s._armed)

    def test_confirmed_turn_rearms_and_restarts_peak(self):
        s = _strategy()
        _flips(s, [(100.0 + 0.26 * t, 3 if t < 20 else 0) for t in range(21)])
        self.assertFalse(s.is_descending)
        self.assertEqual(s.current_peak, 3.0)       # frozen until the turn
        z = 100.0 + 0.26 * 20
        _flips(s, [(z - 0.6 * k, 1) for k in range(1, 5)])
        self.assertTrue(s._armed)
        self.assertEqual(s.current_peak, 1.0)       # restarted from the turn sample
        # Armed again: the next off-peak drop flips back to descent.
        self.assertEqual(_flips(s, [(z - 3.0, 3), (z - 3.6, 0)]), 1)
        self.assertTrue(s.is_descending)


if __name__ == '__main__':
    unittest.main()
