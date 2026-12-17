"""Mission-config latch: optional _.bs_* knobs that arrive after the required set.

The frontseat publishes every _.bs_* value in one burst, in file order, every
PublishPeriod (2 s). expanding_donut and circle_hotspot publish their OPTIONAL
knobs last. The latch must wait a short grace period for them after the
REQUIRED set is complete (Gazebo R3, 2026-11-30: the latch came 0.4 s before
bs_spiral_growth_minutes and the strategy ran on the YAML defaults).

Time is a fake clock patched over time.time.
"""
import logging
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import yaml

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

from backseat_app.processing import BackseatProcessor  # noqa: E402
from backseat_app.sampling_strategies.circle_hotspot import CircleHotspotStrategy  # noqa: E402
from backseat_app.sampling_strategies.expanding_donut import ExpandingDonutStrategy  # noqa: E402

SIM_CFG = os.path.join(_repo, 'backseat_app', 'config', 'app_cfg_sim.yaml')
# getattr: before the fix the tests fail on their asserts, not on import.
GRACE = getattr(BackseatProcessor, 'MISSION_CFG_OPTIONAL_GRACE_SEC', 3.0)
SETTLE = BackseatProcessor.MISSION_CFG_SETTLE_SEC

# tritoncam_expanding_donut.tl publish order: required (+ target_species) first ...
DONUT_REQUIRED = {
    'bs_strategy': 3, 'bs_min_depth_limit': 50, 'bs_max_depth_limit': 150,
    'bs_target_species': 0,
    'bs_signal_threshold': 10, 'bs_thresh_high_signal_counts': 1,
    'bs_thresh_low_signal_counts': 1, 'bs_median_window_samples': 5,
    'bs_ma_window_seconds': 30, 'bs_rudder_start': 15, 'bs_rudder_end': 3,
}
# ... and the optional knobs last (mission values, not the YAML defaults).
DONUT_OPTIONAL = {
    'bs_spiral_growth_minutes': 3, 'bs_max_spiral_minutes': 8,
    'bs_num_profiles_avg_peak_depth': 3,
}

CIRCLE_REQUIRED = {
    'bs_strategy': 1, 'bs_min_depth_limit': 50, 'bs_max_depth_limit': 150,
    'bs_target_species': 0,
    'bs_signal_threshold': 10, 'bs_thresh_high_signal_counts': 1,
    'bs_thresh_low_signal_counts': 1, 'bs_median_window_samples': 5,
    'bs_ma_window_seconds': 30,
}
CIRCLE_OPTIONAL = {
    'bs_max_circle_minutes': 7, 'bs_num_profiles_avg_peak_depth': 4,
}


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


class _FakeSyslog:
    def publish_syslog(self, priority='INFO', msg=''):
        pass


class _LatchTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = Clock(1.7e9)
        p = mock.patch('time.time', self.clock)
        p.start()
        self.addCleanup(p.stop)
        with open(SIM_CFG) as f:
            self.yaml_cfg = yaml.safe_load(f)

    def proc(self, dive_log=False, request_cb=None):
        cfg = yaml.safe_load(yaml.safe_dump(self.yaml_cfg))     # deep copy
        cfg.update({'telemetry_dir': self._tmp.name, 'state_syslog_interval_s': 0,
                    'active_strategy': 'adaptive_yoyo'})
        cfg['dive_log'] = {'enabled': dive_log,
                           'dir': os.path.join(self._tmp.name, 'dive_logs'),
                           'link': os.path.join(self._tmp.name, 'dive.csv'),
                           'extra_vars': {}}
        p = BackseatProcessor(None, cfg, request_slate_cb=request_cb)
        p.syslog = _FakeSyslog()
        self.addCleanup(p.close_dive_log)
        return p

    def slate(self, p, items, ms):
        """One fake decoded slate message through handle_slate_msg (the regular path)."""
        msg = SimpleNamespace(epochMillisec=ms)
        p.decode = lambda data: msg
        p.get_item_names = lambda decoded: list(items)
        p.get_variable = lambda name, decoded: SimpleNamespace(data=[items[name]])
        p.handle_slate_msg('_', b'ignored')

    def yaml_value(self, strategy, key):
        return self.yaml_cfg[strategy][key]


class TestOptionalGrace(_LatchTest):
    def test_donut_late_optional_knobs_are_applied(self):
        # Guard against a vacuous pass: the mission values differ from the YAML defaults.
        self.assertNotEqual(self.yaml_value('expanding_donut', 'spiral_growth_minutes'), 3)
        self.assertNotEqual(self.yaml_value('expanding_donut', 'max_spiral_minutes'), 8)
        self.assertNotEqual(self.yaml_value('expanding_donut', 'num_profiles_avg_peak_depth'), 3)
        p = self.proc()
        p.apply_mission_config(dict(DONUT_REQUIRED))
        self.assertFalse(p._mission_cfg_latched)       # required complete: wait for optional
        self.clock.t += 0.42
        p.apply_mission_config({'bs_spiral_growth_minutes': 3})
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t += 0.44
        p.apply_mission_config({'bs_max_spiral_minutes': 8, 'bs_num_profiles_avg_peak_depth': 3})
        self.assertTrue(p._mission_cfg_latched)        # every allowed knob present: latch now
        s = p.strategy
        self.assertIsInstance(s, ExpandingDonutStrategy)
        self.assertEqual(s.spiral_growth_seconds, 3 * 60.0)
        self.assertEqual(s.max_spiral_seconds, 8 * 60.0)
        self.assertEqual(s.num_profiles_avg, 3)
        self.assertEqual(p.cfg['expanding_donut']['spiral_growth_minutes'], 3.0)

    def test_circle_late_optional_knobs_are_applied(self):
        self.assertNotEqual(self.yaml_value('circle_hotspot', 'max_circle_minutes'), 7)
        self.assertNotEqual(self.yaml_value('circle_hotspot', 'num_profiles_avg_peak_depth'), 4)
        p = self.proc()
        p.apply_mission_config(dict(CIRCLE_REQUIRED))
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t += 0.5
        p.apply_mission_config({'bs_max_circle_minutes': 7})
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t += 0.5
        p.apply_mission_config({'bs_num_profiles_avg_peak_depth': 4})
        self.assertTrue(p._mission_cfg_latched)
        s = p.strategy
        self.assertIsInstance(s, CircleHotspotStrategy)
        self.assertEqual(s.max_circle_seconds, 7 * 60.0)
        self.assertEqual(s.num_profiles_avg, 4)

    def test_missing_optional_latches_after_grace_on_any_slate_msg(self):
        """No further _.bs_* message: a plain depth slate message ends the grace."""
        p = self.proc(dive_log=True)
        p.handle_vehicle_state = lambda depth, now=None: None   # no strategy tick needed
        self.slate(p, dict(DONUT_REQUIRED), ms=1000)
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t += GRACE - 0.1
        self.slate(p, {'depth': 30.0}, ms=2000)
        self.assertFalse(p._mission_cfg_latched)       # not before the grace
        self.assertFalse(p._dive.header_written)
        self.clock.t += 0.1
        with self.assertLogs('backseat_app.processing', level='INFO') as logs:
            self.slate(p, {'depth': 31.0}, ms=3000)
        self.assertTrue(p._mission_cfg_latched)
        self.assertTrue(p._dive.header_written)        # header written at the latch
        missing = [m for m in logs.output if 'optional' in m and 'missing' in m]
        self.assertEqual(len(missing), 1, logs.output)
        self.assertIn('INFO', missing[0])
        for k in ('bs_max_spiral_minutes', 'bs_num_profiles_avg_peak_depth',
                  'bs_spiral_growth_minutes'):
            self.assertIn(k, missing[0])
        # Required knobs applied; optional ones keep the YAML defaults.
        s = p.strategy
        self.assertIsInstance(s, ExpandingDonutStrategy)
        self.assertEqual(s.min_depth, 50.0)
        self.assertEqual(s.spiral_growth_seconds,
                         self.yaml_value('expanding_donut', 'spiral_growth_minutes') * 60.0)

    def test_all_knobs_together_latch_immediately(self):
        p = self.proc()
        with self.assertLogs('backseat_app.processing', level='INFO') as logs:
            p.apply_mission_config(dict(DONUT_REQUIRED, **DONUT_OPTIONAL))
        self.assertTrue(p._mission_cfg_latched)
        self.assertFalse([m for m in logs.output if 'optional' in m and 'missing' in m])
        self.assertEqual(p.strategy.spiral_growth_seconds, 3 * 60.0)

    def test_missing_required_latches_at_settle_timeout_with_warning(self):
        p = self.proc()
        partial = dict(DONUT_REQUIRED)
        del partial['bs_rudder_end']
        t0 = self.clock.t
        p.apply_mission_config(partial)
        self.clock.t = t0 + GRACE + 1.0                # the grace does not apply: required incomplete
        p.apply_mission_config({})
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t = t0 + SETTLE - 0.1
        p.apply_mission_config({})
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t = t0 + SETTLE
        with self.assertLogs('backseat_app.processing', level='WARNING') as logs:
            p.apply_mission_config({})
        self.assertTrue(p._mission_cfg_latched)
        self.assertTrue(any('settle timeout' in m and 'bs_rudder_end' in m
                            for m in logs.output), logs.output)

    def test_values_after_latch_are_ignored(self):
        p = self.proc()
        p.apply_mission_config(dict(DONUT_REQUIRED, **DONUT_OPTIONAL))
        self.assertTrue(p._mission_cfg_latched)        # guard
        strategy = p.strategy
        self.clock.t += 1.0
        p.apply_mission_config({'bs_spiral_growth_minutes': 9, 'bs_strategy': 1})
        self.assertIs(p.strategy, strategy)
        self.assertEqual(p.strategy_name, 'expanding_donut')
        self.assertEqual(p.strategy.spiral_growth_seconds, 3 * 60.0)
        self.assertEqual(p.cfg['expanding_donut']['spiral_growth_minutes'], 3.0)



class TestStrategyGeneration(_LatchTest):
    """bs_strategy is the config generation. A bad id never replaces the last
    valid one. A different valid id starts a new generation."""

    def test_bad_id_keeps_last_valid_strategy_and_settle_timeout_latches(self):
        p = self.proc()
        t0 = self.clock.t
        partial = dict(DONUT_REQUIRED)
        del partial['bs_rudder_end']                   # required incomplete: no grace
        p.apply_mission_config(partial)
        self.clock.t = t0 + 1.0
        p.apply_mission_config({'bs_strategy': 99})    # bad id, never re-sent valid
        self.clock.t = t0 + SETTLE - 0.1
        p.apply_mission_config({})
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t = t0 + SETTLE
        with self.assertLogs('backseat_app.processing', level='WARNING') as logs:
            p.apply_mission_config({})
        self.assertTrue(p._mission_cfg_latched)        # the backstop still works
        self.assertIsInstance(p.strategy, ExpandingDonutStrategy)
        self.assertTrue(any('settle timeout' in m for m in logs.output), logs.output)

    def test_bad_id_mid_burst_does_not_stall_late_optional_knobs(self):
        self.assertNotEqual(self.yaml_value('expanding_donut', 'spiral_growth_minutes'), 3)
        p = self.proc()
        p.apply_mission_config(dict(DONUT_REQUIRED))
        self.clock.t += 0.3
        p.apply_mission_config({'bs_strategy': 99})    # bad id between required and optional
        self.assertFalse(p._mission_cfg_latched)
        self.clock.t += 0.5
        p.apply_mission_config(dict(DONUT_OPTIONAL))
        self.assertTrue(p._mission_cfg_latched)        # every allowed knob: latch at once
        self.assertIsInstance(p.strategy, ExpandingDonutStrategy)
        self.assertEqual(p.strategy.spiral_growth_seconds, 3 * 60.0)
        self.assertEqual(p.strategy.max_spiral_seconds, 8 * 60.0)

    def test_new_valid_strategy_id_starts_a_new_generation(self):
        requests = []
        p = self.proc(request_cb=requests.append)
        donut = dict(DONUT_REQUIRED, bs_max_depth_limit=140, bs_signal_threshold=77)
        p.apply_mission_config(donut)
        self.assertEqual(len(requests), 1)
        self.assertIn('_.bs_rudder_start', requests[0])
        self.clock.t += 0.5
        circle = dict(CIRCLE_REQUIRED, bs_signal_threshold=22, **CIRCLE_OPTIONAL)
        del circle['bs_max_depth_limit']               # the old donut value must not fill it
        with self.assertNoLogs('backseat_app.processing', level='WARNING'):
            p.apply_mission_config(circle)
            self.assertFalse(p._mission_cfg_latched)   # circle required set incomplete
            self.assertEqual(len(requests), 2)         # the circle knobs are requested
            self.assertIn('_.bs_max_circle_minutes', requests[1])
            self.assertNotIn('_.bs_rudder_start', requests[1])
            self.clock.t += 0.5
            p.apply_mission_config({'bs_max_depth_limit': 160})
        self.assertTrue(p._mission_cfg_latched)
        s = p.strategy
        self.assertIsInstance(s, CircleHotspotStrategy)
        self.assertEqual(s.max_depth, 160.0)
        self.assertEqual(s.signal_threshold, 22.0)
        self.assertEqual(s.max_circle_seconds, 7 * 60.0)
        self.assertNotIn('rudder_start', p.cfg['circle_hotspot'])


if __name__ == '__main__':
    unittest.main()
