import os
import sys
import tempfile
import unittest
from unittest import mock

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

from backseat_app import processing  # noqa: E402
from backseat_app.processing import (  # noqa: E402
    BackseatProcessor, accumulate_counts, state_syslog_due)
from backseat_app.sampling_strategies.adaptive_yoyo import AdaptiveYoyoStrategy  # noqa: E402


class TestStateSyslogDue(unittest.TestCase):
    def test_state_change_is_transition(self):
        self.assertEqual(
            state_syslog_due('YOYO_DESCENDING', 'HOCKEY_STOP', 100.0, 50.0, 600.0),
            'transition')

    def test_first_cycle_is_transition(self):
        # last_state None on the very first cycle -> transition (INIT -> state)
        self.assertEqual(
            state_syslog_due(None, 'YOYO_DESCENDING', 10.0, 0.0, 600.0),
            'transition')

    def test_same_state_within_interval_is_none(self):
        self.assertIsNone(
            state_syslog_due('TRANSECT', 'TRANSECT', 100.0, 50.0, 600.0))

    def test_same_state_after_interval_is_heartbeat(self):
        self.assertEqual(
            state_syslog_due('TRANSECT', 'TRANSECT', 700.0, 50.0, 600.0),
            'heartbeat')

    def test_interval_zero_disables_heartbeat(self):
        self.assertIsNone(
            state_syslog_due('TRANSECT', 'TRANSECT', 99999.0, 0.0, 0))

    def test_interval_zero_still_allows_transition(self):
        self.assertEqual(
            state_syslog_due('YOYO_ASCENDING', 'HOCKEY_STOP', 99999.0, 0.0, 0),
            'transition')

    def test_negative_interval_disables_heartbeat(self):
        # a negative interval must NOT be treated as "always due" (tick flood)
        self.assertIsNone(
            state_syslog_due('TRANSECT', 'TRANSECT', 99999.0, 0.0, -5.0))

    def test_none_interval_disables_heartbeat(self):
        self.assertIsNone(
            state_syslog_due('TRANSECT', 'TRANSECT', 99999.0, 0.0, None))

    def test_exact_boundary_is_heartbeat(self):
        # now - last_syslog_time == interval_s -> due (inclusive boundary)
        self.assertEqual(
            state_syslog_due('TRANSECT', 'TRANSECT', 650.0, 50.0, 600.0),
            'heartbeat')


class TestAdaptiveYoyoPeak(unittest.TestCase):
    def _strategy(self):
        return AdaptiveYoyoStrategy({
            'target_priorities': [],
            'adaptive_yoyo': {
                'peak_fraction': 0.5, 'min_peak_threshold': 1.0,
                'min_depth_limit': 0.0, 'max_depth_limit': 1000.0,
                'pitch_angle': 15.0,
                # no smoothing: smoothed == raw
                'median_window_samples': 1, 'ma_window_seconds': 1,
                'sampling_rate_hz': 1,
            },
        })

    def test_flip_tick_reports_pre_reset_peak(self):
        strat = self._strategy()
        c0 = strat.update(100.0, 0)
        c1 = strat.update(100.0, 3)
        c2 = strat.update(100.0, 0)
        self.assertEqual(c0['state'], 'YOYO_DESCENDING')
        self.assertEqual(c1['state'], 'YOYO_DESCENDING')
        self.assertEqual(c2['state'], 'YOYO_ASCENDING')  # the signal edge flipped it
        self.assertEqual(c1.get('peak'), 3.0)
        # the peak that caused the flip, not the reset value
        self.assertEqual(c2.get('peak'), 3.0)
        self.assertEqual(strat.current_peak, 3.0)  # held until the turn is confirmed


class _FakeStrategy:
    """Returns scripted cmds, one dict per tick."""

    def __init__(self, script):
        self.script = list(script)
        self.inputs = []

    def update(self, depth, raw):
        self.inputs.append(raw)
        return self.script.pop(0)


class _FakeSyslog:
    def __init__(self):
        self.msgs = []

    def publish_syslog(self, priority='INFO', msg=''):
        self.msgs.append((priority, msg))


class _StubPublisher:
    def __getattr__(self, name):
        return lambda *a, **k: None


TARGET = 'Bathochordaeus'


class TestStateSyslogMessage(unittest.TestCase):
    """handle_vehicle_state -> state syslog text. No LCM: the processor gets a
    None lcm instance and its publishers are replaced before any tick."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _processor(self, script, interval_s=0):
        cfg = {
            'lcm_data_pub_channel': 'unused_test_channel',
            'telemetry_dir': self._tmp.name,
            'active_strategy': 'adaptive_yoyo',
            'target_priorities': [TARGET],
            'state_syslog_interval_s': interval_s,  # 0 -> transitions only
            'adaptive_yoyo': {
                'peak_fraction': 0.5, 'min_depth_limit': 0.0,
                'max_depth_limit': 1000.0, 'pitch_angle': 15.0,
            },
        }
        proc = BackseatProcessor(None, cfg)
        proc.strategy = _FakeStrategy(script)
        proc.syslog = _FakeSyslog()
        proc.publisher = _StubPublisher()
        return proc

    @staticmethod
    def _cmds(state, smoothed=0.0, peak=0.0):
        return {'state': state, 'pitch': -15.0,
                'smoothed_signal': smoothed, 'peak': peak}

    def _tick(self, proc, n_target, depth=100.4):
        # a non-target class too: only the target-filtered count must be summed
        accumulate_counts(proc._accum_counts, {TARGET: n_target, 'Nanomia': 7})
        proc.handle_vehicle_state(depth)

    def test_transition_reports_targets_since_last_msg(self):
        D, A = 'YOYO_DESCENDING', 'YOYO_ASCENDING'
        proc = self._processor([self._cmds(D), self._cmds(D), self._cmds(D),
                                self._cmds(A, smoothed=0.0, peak=0.083)])
        for n in (2, 0, 1, 0):
            self._tick(proc, n)
        msgs = [m for _, m in proc.syslog.msgs]
        self.assertEqual(len(msgs), 2)
        # first cycle: INIT transition; carries its own tick's detections
        self.assertIn('INIT -> YOYO_DESCENDING', msgs[0])
        self.assertIn('2 targets since last msg', msgs[0])
        # the flip tick itself has 0 detections: a one-tick count would print 0
        self.assertEqual(
            msgs[1],
            'adaptive_yoyo: YOYO_DESCENDING -> YOYO_ASCENDING '
            '(depth 100.4m, smoothed 0.000, peak 0.083, 1 targets since last msg)')
        self.assertTrue(all(p == 'IMPORTANT' for p, _ in proc.syslog.msgs))

    def test_sum_resets_only_when_syslog_published(self):
        D = 'YOYO_DESCENDING'
        proc = self._processor([self._cmds(D)] * 4)
        self.assertEqual(proc._targets_since_syslog, 0)  # __init__
        sums = []
        for n in (2, 3, 0, 4):
            self._tick(proc, n)
            sums.append(proc._targets_since_syslog)
        # tick 1 publishes (INIT) and resets; later ticks publish nothing
        self.assertEqual(len(proc.syslog.msgs), 1)
        self.assertEqual(sums, [0, 3, 3, 7])

    def test_heartbeat_reports_and_resets_sum(self):
        D = 'YOYO_DESCENDING'
        proc = self._processor([self._cmds(D, smoothed=0.05, peak=0.1)] * 4,
                               interval_s=600.0)
        with mock.patch.object(processing.time, 'time') as clock:
            for t, n in ((1000.0, 1), (1100.0, 2), (1200.0, 3), (1700.0, 0)):
                clock.return_value = t
                self._tick(proc, n)
        msgs = [m for _, m in proc.syslog.msgs]
        self.assertEqual(len(msgs), 2)  # INIT transition + one heartbeat
        self.assertEqual(
            msgs[1],
            'adaptive_yoyo: state YOYO_DESCENDING '
            '(depth 100.4m, smoothed 0.050, peak 0.100, 5 targets since last msg)')
        self.assertEqual(proc._targets_since_syslog, 0)

    def test_peak_formatting(self):
        proc = self._processor([self._cmds('YOYO_DESCENDING', smoothed=0.05, peak=3)])
        self._tick(proc, 0)
        msg = proc.syslog.msgs[0][1]
        self.assertIn('smoothed 0.050', msg)
        self.assertIn('peak 3.000', msg)

    def test_missing_peak_is_omitted(self):
        # e.g. other strategies return smoothed_signal but no peak
        proc = self._processor([{'state': 'CIRCLE', 'smoothed_signal': 0.25}])
        self._tick(proc, 1)
        msg = proc.syslog.msgs[0][1]
        self.assertNotIn('peak', msg)
        # the rest is still reported (guards against a vacuous pass)
        self.assertEqual(
            msg, 'adaptive_yoyo: INIT -> CIRCLE '
                 '(depth 100.4m, smoothed 0.250, 1 targets since last msg)')

    def test_missing_smoothed_is_omitted(self):
        proc = self._processor([{'state': 'CIRCLE', 'peak': 2.5}])
        self._tick(proc, 0)
        msg = proc.syslog.msgs[0][1]
        self.assertNotIn('smoothed', msg)
        self.assertEqual(
            msg, 'adaptive_yoyo: INIT -> CIRCLE '
                 '(depth 100.4m, peak 2.500, 0 targets since last msg)')

    def test_missing_both_is_omitted(self):
        proc = self._processor([{'state': 'CIRCLE'}])
        self._tick(proc, 0)
        self.assertEqual(
            proc.syslog.msgs[0][1],
            'adaptive_yoyo: INIT -> CIRCLE (depth 100.4m, 0 targets since last msg)')


class TestHockeyStopSyslog(unittest.TestCase):
    """Real HockeyStopStrategy -> state syslog text and acoustic telemetry abbrev."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.t = 5000.0
        # Patch the time module itself (strategy timers + processor rate limit).
        for name in ('time.time', 'time.monotonic'):
            p = mock.patch(name, lambda: self.t)
            p.start()
            self.addCleanup(p.stop)

    def test_transect_transitions_and_abbrev(self):
        cfg = {
            'lcm_data_pub_channel': 'unused_test_channel',
            'telemetry_dir': self._tmp.name,
            'active_strategy': 'hockey_stop',
            'target_priorities': [TARGET],
            'state_syslog_interval_s': 0,
            'hockey_stop': {
                'min_depth_limit': 20.0, 'max_depth_limit': 100.0,
                'post_detection_pattern': 'stop', 'arm_delay_sec': 5.0,
                'stop_brake_sec': 3.0, 'stop_hold_sec': 3.0, 'detection_threshold': 1,
            },
        }
        proc = BackseatProcessor(None, cfg)
        proc.syslog = _FakeSyslog()
        proc.publisher = _StubPublisher()
        states = []
        for k in range(14):        # arm delay, trigger at k=5, brake, hold, resume
            self.t += 1.0
            accumulate_counts(proc._accum_counts, {TARGET: 1 if k == 5 else 0})
            states.append(proc.handle_vehicle_state(55.0)['state'])
        self.assertEqual(states[5], 'HOCKEY_STOP')        # guard: the trigger fired
        self.assertEqual(states[-1], 'TRANSECT')          # guard: resumed
        msgs = [m for _, m in proc.syslog.msgs]
        self.assertTrue(msgs[0].startswith('hockey_stop: INIT -> TRANSECT '), msgs)
        self.assertTrue(any(m.startswith('hockey_stop: TRANSECT -> HOCKEY_STOP ') for m in msgs),
                        msgs)
        self.assertTrue(any(m.startswith('hockey_stop: STOP_HOLD -> TRANSECT ') for m in msgs),
                        msgs)
        self.assertFalse([m for m in msgs if 'YOYO' in m], msgs)
        with open(proc.telemetry_file) as f:
            rows = [line.strip().split(',') for line in f if not line.startswith('#')]
        self.assertEqual(len(rows), 14)                    # guard: one line per tick
        abbrevs = [r[5] for r in rows]
        self.assertEqual(abbrevs[0], 'TR')
        self.assertEqual(abbrevs[5], 'HS')
        self.assertIn('SH', abbrevs)
        self.assertEqual(abbrevs[-1], 'TR')
        self.assertFalse({'YD', 'YA'} & set(abbrevs))


if __name__ == '__main__':
    unittest.main()
