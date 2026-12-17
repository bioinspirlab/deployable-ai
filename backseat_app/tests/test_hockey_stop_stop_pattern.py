"""hockey_stop 'stop' pattern: brake, hold still at the detection depth, resume.

Clock: HockeyStopStrategy reads time.monotonic() itself, so every test patches
it with a FakeClock and advances it 1 s per tick. time.time() is patched to a
WallClock that follows the FakeClock plus an offset; the strategy must ignore
it (see test_wall_clock_jump_does_not_extend_brake).

Arm delay (all patterns): the trigger arms when now - F >= arm_delay_sec,
where F is the time of the FIRST update() call, and again when now - X >=
arm_delay_sec after each return to TRANSECT at tick X (LEG exit or STOP_HOLD
resume). Before that, detections are fed to the window as 0. For 'stop', the
post-resume rearm_holdoff_sec (60 s) applies on top (the larger one wins).

Boundary convention for the 'stop' pattern (trigger tick = T):
  - T .. T+stop_brake_sec-1                       HOCKEY_STOP (speed -1, rudder 0)
  - T+stop_brake_sec .. T+brake+hold-1            STOP_HOLD   (speed 0, rudder 0)
  - T+brake+hold (= resume tick R)                TRANSECT    (speed transit_speed)
  Each tick reports the outputs of the state it reports: a phase ends on the
  first tick where its elapsed time >= its duration, and that tick already
  carries the next phase's commands.
  Hold-off: detections are fed to the window as 0 while now - R < rearm_holdoff_sec.

The other patterns keep the old convention: the brake->LEG and LEG->TRANSECT
transition ticks report the new state with the previous state's commands.
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

from backseat_app.processing import BackseatProcessor, STATE_ABBREV  # noqa: E402
from backseat_app.sampling_strategies.hockey_stop import (  # noqa: E402
    HockeyStopStrategy, PATTERN_IDS)

TARGET = 'Apolemia'
CLOCK_PATH = 'backseat_app.sampling_strategies.hockey_stop.time.monotonic'
WALL_PATH = 'backseat_app.sampling_strategies.hockey_stop.time.time'


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t


class WallClock:
    """time.time() stand-in: follows a FakeClock plus a settable offset."""

    def __init__(self, clock, offset=0.0):
        self.clock = clock
        self.offset = float(offset)

    def __call__(self):
        return self.clock.t + self.offset


def patch_clocks(test, clock):
    """Patch time.monotonic -> clock and time.time -> WallClock(clock)."""
    wall = WallClock(clock, offset=1.7e9)
    for path, fake in ((CLOCK_PATH, clock), (WALL_PATH, wall)):
        patcher = mock.patch(path, fake)
        patcher.start()
        test.addCleanup(patcher.stop)
    return wall


def hockey_cfg(pattern='stop', **overrides):
    block = {
        'min_depth_limit': 20.0,
        'max_depth_limit': 100.0,
        'pitch_angle': 15.0,
        'hockey_stop_duration_sec': 15.0,
        'hockey_stop_speed': -1.0,
        'hockey_stop_rudder': 30.0,
        'leg_rudder_angle': 12.0,
        'leg_speed': 1.0,
        'leg_timeout_no_detection_sec': 30.0,
        'detection_threshold': 1,
        'detection_max_gap_sec': 30.0,
        'post_detection_pattern': pattern,
        'max_leg_minutes': 0.0,
        # 0.8, not the 1.0 default, so the tests prove the key is read
        'transit_speed': 0.8,
        'stop_brake_sec': 10.0,
        'stop_hold_sec': 10.0,
        'rearm_holdoff_sec': 60.0,
        'arm_delay_sec': 5.0,
    }
    block.update(overrides)
    return {'target_priorities': [TARGET], 'hockey_stop': block}


class _ClockedTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.wall = patch_clocks(self, self.clock)

    def make(self, pattern='stop', **overrides):
        return HockeyStopStrategy(hockey_cfg(pattern, **overrides))

    def tick(self, s, depth=50.0, count=0):
        """Advance the clock 1 s, then run one update."""
        self.clock.t += 1.0
        return s.update(depth, {TARGET: count})

    def run_to_trigger(self, s, depth=55.0):
        """Five quiet TRANSECT ticks (F .. F+4, covering the 5 s 'stop' arm delay),
        then a detection tick at F+5. Returns (T, cmds at T).
        The first-tick cases are tested on their own in TestArmDelay."""
        for _ in range(5):
            c = self.tick(s, depth=50.0)
            self.assertEqual(c['state'], 'TRANSECT')
        c = self.tick(s, depth=depth, count=1)
        self.assertEqual(c['state'], 'HOCKEY_STOP')   # guard: the trigger fired
        return self.clock.t, c

    def run_stop_sequence(self, s, depth=55.0, hold_depth=57.0):
        """Trigger, then tick through brake + hold to the resume tick R.
        Returns (T, R, [cmds for T..R])."""
        T, c = self.run_to_trigger(s, depth=depth)
        seq = [c]
        for _ in range(20):
            d = depth + 1.0 if len(seq) < 10 else hold_depth
            seq.append(self.tick(s, depth=d))
        return T, self.clock.t, seq


class TestStopSequence(_ClockedTest):
    def test_transit_speed_published_every_transect_tick(self):
        s = self.make()
        for _ in range(3):
            c = self.tick(s, depth=50.0)
            self.assertEqual(c['state'], 'TRANSECT')
            self.assertEqual(c['speed'], 0.8)
            self.assertEqual(c['in_leg'], 0)

    def test_state_sequence_exact_ticks(self):
        s = self.make()
        T, R, seq = self.run_stop_sequence(s)
        self.assertEqual(R - T, 20.0)
        states = [c['state'] for c in seq]
        self.assertEqual(states,
                         ['HOCKEY_STOP'] * 10 + ['STOP_HOLD'] * 10 + ['TRANSECT'])

    def test_brake_outputs(self):
        s = self.make()
        _, _, seq = self.run_stop_sequence(s)
        brake = seq[:10]
        self.assertTrue(all(c['state'] == 'HOCKEY_STOP' for c in brake))  # guard
        for c in brake:
            self.assertEqual(c['speed'], -1.0)
            self.assertEqual(c['rudder'], 0.0)
            self.assertEqual(c['rudder_command'], 0.0)
            self.assertEqual(c['in_leg'], 1)
            self.assertEqual(c['leg_depth'], 55.0)

    def test_hold_outputs(self):
        s = self.make()
        _, _, seq = self.run_stop_sequence(s, depth=55.0, hold_depth=57.0)
        hold = seq[10:20]
        self.assertTrue(all(c['state'] == 'STOP_HOLD' for c in hold))  # guard
        for c in hold:
            self.assertEqual(c['speed'], 0.0)
            self.assertIsNotNone(c['speed'])      # 0.0 must reach the publisher
            self.assertEqual(c['rudder_command'], 0.0)
            self.assertEqual(c['rudder'], 0.0)
            self.assertEqual(c['in_leg'], 1)
            self.assertEqual(c['leg_depth'], 55.0)
            # same proportional depth hold as LEG: (57 - 55) * 2 = +4 deg
            self.assertAlmostEqual(c['pitch'], 4.0)

    def test_hold_pitch_is_clamped(self):
        """The strategy pitch is clamped to +/-pitch_angle. Note: the frontseat
        holds depth from _.LegDepth (Guidance:Pitch depth=LegDepth), not from
        this pitch. hockey_stop sends no _.GoDown, so the pitch is sim-only."""
        s = self.make()
        _, _, seq = self.run_stop_sequence(s, depth=55.0, hold_depth=95.0)
        hold = seq[10:20]
        self.assertTrue(all(c['state'] == 'STOP_HOLD' for c in hold))  # guard
        for c in hold:
            self.assertEqual(c['pitch'], 15.0)

    def test_resume_shallow_enters_transect_at_transit_speed(self):
        # was: above mid-band -> YOYO_DESCENDING, pitch -15
        s = self.make()
        _, _, seq = self.run_stop_sequence(s, hold_depth=57.0)
        self.assertEqual(seq[-2]['state'], 'STOP_HOLD')   # guard: resumed from the hold
        c = seq[-1]
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['pitch'], 0.0)
        self.assertEqual(c['speed'], 0.8)
        self.assertEqual(c['in_leg'], 0)
        self.assertEqual(c['rudder_command'], 0.0)   # 'stop' transect pre-loads LegRudder = 0
        c = self.tick(s, depth=57.0)
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['speed'], 0.8)

    def test_resume_deep_enters_transect(self):
        # was: below mid-band -> YOYO_ASCENDING, pitch +15. No mid-band rule now.
        s = self.make()
        _, _, seq = self.run_stop_sequence(s, depth=80.0, hold_depth=80.0)
        self.assertEqual(seq[-2]['state'], 'STOP_HOLD')   # guard: resumed from the hold
        c = seq[-1]
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['pitch'], 0.0)
        self.assertEqual(c['speed'], 0.8)

    def test_window_reset_on_resume(self):
        s = self.make()
        T, _ = self.run_to_trigger(s)
        # detections during the stop must not carry over into the next search
        for _ in range(19):
            self.tick(s, depth=56.0, count=1)
        c = self.tick(s, depth=56.0, count=1)
        self.assertEqual(c['state'], 'TRANSECT')  # guard: resumed
        self.assertEqual(s.detection_count, 0)

    def test_yaml_defaults(self):
        cfg = hockey_cfg('stop')
        for k in ('transit_speed', 'stop_brake_sec', 'stop_hold_sec', 'rearm_holdoff_sec',
                  'arm_delay_sec'):
            del cfg['hockey_stop'][k]
        s = HockeyStopStrategy(cfg)
        self.assertEqual(s.arm_delay_sec, 5.0)
        self.assertEqual(s.transit_speed, 1.0)
        self.assertEqual(s.stop_brake_sec, 10.0)
        self.assertEqual(s.stop_hold_sec, 10.0)
        self.assertEqual(s.rearm_holdoff_sec, 60.0)


class TestTransectRudder(_ClockedTest):
    """TRANSECT sends the rudder the stop starts with (0 for 'stop', else
    hockey_stop_rudder), so the frontseat's LegRudder is right when the leg
    starts. The sim kinematics rudder stays None (straight)."""

    def test_stop_pattern_transect_rudder_zero(self):
        s = self.make('stop')
        for depth in (50.0, 100.0, 10.0):   # at and past the band edges
            c = self.tick(s, depth=depth)
            self.assertEqual(c['state'], 'TRANSECT')  # guard
            self.assertEqual(c['rudder_command'], 0.0)
            self.assertIsNotNone(c['rudder_command'])
            self.assertIsNone(c['rudder'])

    def test_other_patterns_transect_presets_hockey_rudder(self):
        for pattern in ('straight', 'circle', 'spiral'):
            s = self.make(pattern)
            for depth in (50.0, 100.0, 10.0):
                c = self.tick(s, depth=depth)
                self.assertEqual(c['state'], 'TRANSECT')  # guard
                self.assertEqual(c['rudder_command'], 30.0)   # hockey_stop_rudder
                self.assertIsNone(c['rudder'])


class TestTransectLegDepthPreset(_ClockedTest):
    """TRANSECT ticks pre-set leg_depth = clamp(current depth, band), so the
    frontseat's LegDepth is already right when its Leg aggregate starts."""

    def test_transect_leg_depth_is_clamped_current_depth(self):
        for pattern in ('stop', 'circle'):
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                for depth, expected in ((50.0, 50.0), (57.3, 57.3), (100.0, 100.0),
                                        (150.0, 100.0), (20.0, 20.0), (5.0, 20.0)):
                    c = self.tick(s, depth=depth)
                    self.assertEqual(c['state'], 'TRANSECT')
                    self.assertEqual(c['in_leg'], 0)
                    self.assertEqual(c['leg_depth'], expected)

    def test_trigger_tick_matches_previous_transect_preset(self):
        # Tolerance: |trigger leg_depth - previous transect leg_depth| <= the depth
        # change over one tick (0.4 m here). With equal depths it is exact.
        step = 0.4
        for pattern in ('stop', 'circle'):
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                depth = 50.0
                prev = None
                for _ in range(6):                     # covers the 5 s arm delay
                    depth += step
                    prev = self.tick(s, depth=depth)
                    self.assertEqual(prev['state'], 'TRANSECT')
                depth += step
                trig = self.tick(s, depth=depth, count=1)
                self.assertEqual(trig['state'], 'HOCKEY_STOP')   # guard
                self.assertAlmostEqual(trig['leg_depth'], depth)
                self.assertLessEqual(abs(trig['leg_depth'] - prev['leg_depth']),
                                     step + 1e-9)

    def test_trigger_tick_clamped_matches_preset_exactly(self):
        for det_depth, expected in ((150.0, 100.0), (18.0, 20.0)):
            with self.subTest(det_depth=det_depth):
                s = self.make('stop')
                prev = None
                for _ in range(6):
                    prev = self.tick(s, depth=det_depth)
                self.assertNotEqual(prev['state'], 'HOCKEY_STOP')
                trig = self.tick(s, depth=det_depth, count=1)
                self.assertEqual(trig['state'], 'HOCKEY_STOP')   # guard
                self.assertEqual(prev['leg_depth'], expected)
                self.assertEqual(trig['leg_depth'], expected)

    def test_leg_states_keep_target_leg_depth(self):
        s = self.make('stop')
        _, _, seq = self.run_stop_sequence(s, depth=55.0, hold_depth=58.0)
        for c in seq[:20]:
            self.assertIn(c['state'], ('HOCKEY_STOP', 'STOP_HOLD'))  # guard
            self.assertEqual(c['leg_depth'], 55.0)    # not the current depth
        self.assertEqual(seq[-1]['leg_depth'], 58.0)  # TRANSECT again: pre-set resumes
        self.assertEqual(s.target_leg_depth, 55.0)    # semantics unchanged


class TestArmDelay(_ClockedTest):
    """'stop': no trigger until TRANSECT has sent rudder 0 / InLeg 0 for
    arm_delay_sec, measured from the first update() call."""

    def test_stop_detection_on_first_update_does_not_trigger(self):
        s = self.make('stop')
        c = self.tick(s, depth=50.0, count=5)
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['rudder_command'], 0.0)
        self.assertEqual(c['in_leg'], 0)
        self.assertEqual(s.detection_count, 0)   # fed as 0, not just un-triggered

    def test_stop_arm_boundary(self):
        s = self.make('stop')
        F = self.clock.t + 1.0
        for k in range(5):                        # F .. F+4, all with a detection
            c = self.tick(s, depth=50.0, count=1)
            self.assertEqual(self.clock.t, F + k)
            self.assertEqual(c['state'], 'TRANSECT')
            self.assertEqual(c['in_leg'], 0)
        c = self.tick(s, depth=50.0, count=1)
        self.assertEqual(self.clock.t, F + 5.0)
        self.assertEqual(c['state'], 'HOCKEY_STOP')

    def test_arm_delay_runs_from_first_update_not_construction(self):
        s = self.make('stop')
        self.clock.t += 100.0                     # long gap before the first update
        c = self.tick(s, depth=50.0, count=1)
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['in_leg'], 0)

    def test_circle_does_not_trigger_on_first_update(self):
        # INVERTED (was test_circle_triggers_on_first_update): the arm delay
        # now applies to all patterns.
        s = self.make('circle')
        c = self.tick(s, depth=50.0, count=1)
        self.assertEqual(c['state'], 'TRANSECT')

    def test_legacy_stop_arm_delay_key(self):
        cfg = hockey_cfg('circle')
        del cfg['hockey_stop']['arm_delay_sec']
        cfg['hockey_stop']['stop_arm_delay_sec'] = 7.0
        self.assertEqual(HockeyStopStrategy(cfg).arm_delay_sec, 7.0)
        cfg['hockey_stop']['arm_delay_sec'] = 3.0       # new key wins
        self.assertEqual(HockeyStopStrategy(cfg).arm_delay_sec, 3.0)


class TestArmDelayAllPatterns(_ClockedTest):
    """straight / circle / spiral: no InLeg=1 before a TRANSECT slate has
    pre-set _.LegDepth, at start-up and after every LEG exit."""

    PATTERNS = ('straight', 'circle', 'spiral')

    def test_first_update_boundary(self):
        for pattern in self.PATTERNS:
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                F = self.clock.t + 1.0
                for k in range(5):                    # F .. F+4, each with a detection
                    c = self.tick(s, depth=150.0, count=1)
                    self.assertEqual(self.clock.t, F + k)
                    self.assertEqual(c['state'], 'TRANSECT')
                    self.assertEqual(c['in_leg'], 0)
                    self.assertEqual(c['leg_depth'], 100.0)
                c = self.tick(s, depth=150.0, count=1)
                self.assertEqual(self.clock.t, F + 5.0)
                self.assertEqual(c['state'], 'HOCKEY_STOP')
                self.assertEqual(c['leg_depth'], 100.0)

    def _run_to_leg_exit(self, s):
        """Trigger, brake, LEG, exit. Returns X (the exit tick time)."""
        T, _ = self.run_to_trigger(s, depth=55.0)
        while True:
            c = self.tick(s, depth=55.0)
            if c['state'] == 'TRANSECT':
                break
            self.assertLess(self.clock.t, T + 100.0)  # guard: the leg must end
        self.assertEqual(self.clock.t, T + 45.0)
        return self.clock.t

    def test_after_leg_exit_boundary(self):
        for pattern in self.PATTERNS:
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                X = self._run_to_leg_exit(s)
                for k in range(1, 5):                 # X+1 .. X+4, each with a detection
                    c = self.tick(s, depth=55.0, count=1)
                    self.assertEqual(self.clock.t, X + k)
                    self.assertEqual(c['state'], 'TRANSECT')
                    self.assertEqual(c['in_leg'], 0)
                    self.assertEqual(c['leg_depth'], 55.0)
                c = self.tick(s, depth=55.0, count=1)
                self.assertEqual(self.clock.t, X + 5.0)
                self.assertEqual(c['state'], 'HOCKEY_STOP')


class TestWallClock(_ClockedTest):
    def test_wall_clock_jump_does_not_extend_brake(self):
        s = self.make('stop')
        T, c = self.run_to_trigger(s)
        states = [c['state']]
        for k in range(20):
            if k == 4:
                self.wall.offset -= 300.0         # time.time() jumps back mid-brake
            states.append(self.tick(s, depth=56.0)['state'])
        self.assertEqual(states,
                         ['HOCKEY_STOP'] * 10 + ['STOP_HOLD'] * 10 + ['TRANSECT'])


class TestHoldOff(_ClockedTest):
    def _resumed(self):
        s = self.make()
        _, R, seq = self.run_stop_sequence(s)
        self.assertEqual(seq[-1]['state'], 'TRANSECT')   # guard: resumed
        return s, R

    def _tick_until(self, s, t_target, depth=50.0):
        while self.clock.t < t_target - 1.0:
            c = self.tick(s, depth=depth)
            self.assertEqual(c['state'], 'TRANSECT')

    def test_detection_at_30s_ignored_then_61s_triggers(self):
        s, R = self._resumed()
        self._tick_until(s, R + 30.0)
        c = self.tick(s, depth=50.0, count=5)
        self.assertEqual(self.clock.t, R + 30.0)
        self.assertNotEqual(c['state'], 'HOCKEY_STOP')
        self.assertEqual(s.detection_count, 0)       # fed as 0, not just un-triggered
        self._tick_until(s, R + 61.0)                # asserts no trigger on the way
        c = self.tick(s, depth=50.0, count=1)
        self.assertEqual(self.clock.t, R + 61.0)
        self.assertEqual(c['state'], 'HOCKEY_STOP')

    def test_holdoff_boundary(self):
        # armed when now - R >= rearm_holdoff_sec
        s, R = self._resumed()
        self._tick_until(s, R + 59.0)
        c = self.tick(s, depth=50.0, count=1)
        self.assertEqual(self.clock.t, R + 59.0)
        self.assertNotEqual(c['state'], 'HOCKEY_STOP')
        c = self.tick(s, depth=50.0, count=1)
        self.assertEqual(self.clock.t, R + 60.0)
        self.assertEqual(c['state'], 'HOCKEY_STOP')

    def test_second_stop_runs_full_sequence(self):
        s, R = self._resumed()
        self._tick_until(s, R + 61.0)
        c = self.tick(s, depth=40.0, count=1)
        self.assertEqual(c['state'], 'HOCKEY_STOP')
        self.assertEqual(c['leg_depth'], 40.0)
        states = [c['state']] + [self.tick(s, depth=40.0)['state'] for _ in range(20)]
        self.assertEqual(states,
                         ['HOCKEY_STOP'] * 10 + ['STOP_HOLD'] * 10 + ['TRANSECT'])


class TestDepthClamp(_ClockedTest):
    def _hold_leg_depth(self, det_depth):
        s = self.make()
        _, _, seq = self.run_stop_sequence(s, depth=det_depth, hold_depth=det_depth)
        self.assertEqual(seq[0]['state'], 'HOCKEY_STOP')   # guard
        self.assertEqual(seq[10]['state'], 'STOP_HOLD')    # guard
        return seq[0]['leg_depth'], seq[10]['leg_depth']

    def test_shallow_detection_clamped_to_min(self):
        # 18 m: inside the 3 m trigger margin above min_depth 20 m
        self.assertEqual(self._hold_leg_depth(18.0), (20.0, 20.0))

    def test_deep_detection_clamped_to_max(self):
        self.assertEqual(self._hold_leg_depth(150.0), (100.0, 100.0))


class TestTriggerDepthGate(_ClockedTest):
    """Detections shallower than min_depth - trigger_depth_margin_m (20 - 3 m)
    do not count, so surfacing and comms ascents do not trigger a stop."""

    def _detect_at(self, depth, **overrides):
        s = self.make(**overrides)
        for _ in range(5):                       # past the 5 s arm delay
            self.tick(s, depth=50.0)
        return s, self.tick(s, depth=depth, count=1)

    def test_detection_above_margin_ignored(self):
        s, c = self._detect_at(16.9)
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['in_leg'], 0)
        c = self.tick(s, depth=50.0)             # the shallow count never entered the window
        self.assertEqual(c['state'], 'TRANSECT')

    def test_detection_at_margin_triggers(self):
        _, c = self._detect_at(17.0)
        self.assertEqual(c['state'], 'HOCKEY_STOP')
        self.assertEqual(c['leg_depth'], 20.0)

    def test_margin_key_is_read(self):
        _, c = self._detect_at(19.9, trigger_depth_margin_m=0.0)
        self.assertEqual(c['state'], 'TRANSECT')

    def test_surface_detection_ignored_all_patterns(self):
        for pattern in ('straight', 'circle', 'spiral', 'stop'):
            _, c = self._detect_at(0.3, pattern=pattern)
            self.assertEqual(c['state'], 'TRANSECT', pattern)


class TestCirclePatternRegression(_ClockedTest):
    def test_circle_brake_leg_exit_and_retrigger(self):
        s = self.make('circle')
        T, c = self.run_to_trigger(s, depth=55.0)
        brake = [c] + [self.tick(s, depth=55.0) for _ in range(14)]   # T .. T+14
        for c in brake:
            self.assertEqual(c['state'], 'HOCKEY_STOP')
            self.assertEqual(c['speed'], -1.0)
            self.assertEqual(c['rudder_command'], 30.0)   # hockey_stop_rudder
            self.assertEqual(c['in_leg'], 1)
        # T+15: old convention, reports LEG with the brake's commands
        c = self.tick(s, depth=55.0)
        self.assertEqual(self.clock.t, T + 15.0)
        self.assertEqual(c['state'], 'LEG')
        self.assertEqual(c['speed'], -1.0)
        # LEG proper: leg_speed + leg_rudder, until T+45 (30 s quiet after LEG entry)
        for _ in range(29):
            c = self.tick(s, depth=55.0)
            self.assertEqual(c['state'], 'LEG')
            self.assertEqual(c['speed'], 1.0)
            self.assertEqual(c['rudder_command'], 12.0)
            self.assertEqual(c['in_leg'], 1)
        c = self.tick(s, depth=55.0)
        self.assertEqual(self.clock.t, T + 45.0)
        self.assertEqual(c['state'], 'TRANSECT')
        # TRANSECT publishes transit_speed
        c = self.tick(s, depth=55.0)
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['speed'], 0.8)
        # INVERTED (was: an immediate detection after the leg exit triggers
        # again): the arm delay now applies after every LEG exit. X = T+45.
        for _ in range(3):                             # T+47 .. T+49
            c = self.tick(s, depth=55.0, count=1)
            self.assertEqual(c['state'], 'TRANSECT')
        c = self.tick(s, depth=55.0, count=1)          # T+50 = X + arm_delay
        self.assertEqual(self.clock.t, T + 50.0)
        self.assertEqual(c['state'], 'HOCKEY_STOP')
        self.assertEqual(c['rudder_command'], 30.0)

    def test_circle_transect_speed_before_trigger(self):
        s = self.make('circle')
        c = self.tick(s)
        self.assertEqual(c['state'], 'TRANSECT')
        self.assertEqual(c['speed'], 0.8)

    def _brake_then_leg(self, s):
        """Trigger at T, brake T..T+14, LEG reported at T+15. Returns
        [cmds for T+16 .. T+44] (LEG proper), after asserting the exit at T+45."""
        T, c = self.run_to_trigger(s, depth=55.0)
        self.assertEqual(c['rudder_command'], 30.0)
        for _ in range(14):
            c = self.tick(s, depth=55.0)
            self.assertEqual(c['state'], 'HOCKEY_STOP')
            self.assertEqual(c['rudder_command'], 30.0)
        c = self.tick(s, depth=55.0)
        self.assertEqual(c['state'], 'LEG')
        leg = [self.tick(s, depth=55.0) for _ in range(29)]
        for c in leg:
            self.assertEqual(c['state'], 'LEG')
            self.assertEqual(c['speed'], 1.0)
            self.assertEqual(c['in_leg'], 1)
        c = self.tick(s, depth=55.0)
        self.assertEqual(self.clock.t, T + 45.0)
        self.assertEqual(c['state'], 'TRANSECT')
        c = self.tick(s, depth=55.0)
        self.assertEqual(c['speed'], 0.8)
        self.assertEqual(c['rudder_command'], 30.0)   # next stop's rudder, pre-set
        return leg

    def test_straight_leg_rudder_zero_and_exit(self):
        leg = self._brake_then_leg(self.make('straight'))
        for c in leg:
            self.assertEqual(c['rudder_command'], 0.0)

    def test_spiral_rudder_decays_and_exit(self):
        # 15 s growth window: leg_rudder 12 -> spiral_end_rudder 5, then hold
        s = self.make('spiral', spiral_growth_minutes=0.25, spiral_end_rudder=5.0)
        leg = self._brake_then_leg(s)
        rudders = [c['rudder_command'] for c in leg]       # elapsed 1 .. 29 s in LEG
        for e, r in enumerate(rudders, start=1):
            expected = 12.0 - 7.0 * min(1.0, e / 15.0)
            self.assertAlmostEqual(r, expected)
        self.assertLess(rudders[0], 12.0)
        self.assertTrue(all(a >= b for a, b in zip(rudders, rudders[1:])))
        self.assertEqual(rudders[-1], 5.0)


class TestPatternConfig(unittest.TestCase):
    def test_pattern_ids(self):
        self.assertEqual(PATTERN_IDS[3], 'stop')
        self.assertEqual(HockeyStopStrategy.FRONTSEAT_ENUMS['post_detection_pattern'][3], 'stop')

    def test_invalid_pattern_raises(self):
        with self.assertRaises(ValueError):
            HockeyStopStrategy(hockey_cfg('zigzag'))

    def test_stop_pattern_accepted(self):
        self.assertEqual(HockeyStopStrategy(hockey_cfg('STOP')).post_detection_pattern, 'stop')

    def test_new_keys_are_not_frontseat_knobs(self):
        knobs = HockeyStopStrategy.FRONTSEAT_PARAMS | HockeyStopStrategy.FRONTSEAT_OPTIONAL_PARAMS
        for k in ('transit_speed', 'stop_brake_sec', 'stop_hold_sec', 'rearm_holdoff_sec'):
            self.assertNotIn(k, knobs)

    def test_state_abbrev(self):
        self.assertEqual(STATE_ABBREV['STOP_HOLD'], 'SH')
        self.assertEqual(STATE_ABBREV['TRANSECT'], 'TR')
        # adaptive_yoyo still reports the yoyo states
        self.assertEqual(STATE_ABBREV['YOYO_DESCENDING'], 'YD')
        self.assertEqual(STATE_ABBREV['YOYO_ASCENDING'], 'YA')
        self.assertEqual(len(set(STATE_ABBREV.values())), len(STATE_ABBREV))


class TestTransectState(_ClockedTest):
    """hockey_stop has one search state, TRANSECT. The frontseat holds a fixed
    TransectDepth, so the depth never changes the state. TRANSECT pitch is 0."""

    PATTERNS = ('straight', 'circle', 'spiral', 'stop')

    def test_initial_state_is_transect(self):
        for pattern in self.PATTERNS:
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                self.assertEqual(s.state, 'TRANSECT')      # before the first update()
                c = self.tick(s, depth=50.0)
                self.assertEqual(c['state'], 'TRANSECT')
                self.assertEqual(c['pitch'], 0.0)
                self.assertEqual(c['speed'], 0.8)

    def test_depth_never_changes_the_search_state(self):
        # 0.3 m (surface), 50 m (mid), 150 m (below max 100), and the edges 20 / 100 m
        for pattern in self.PATTERNS:
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                for depth in (0.3, 50.0, 150.0, 100.0, 20.0, 0.3, 150.0):
                    c = self.tick(s, depth=depth)
                    self.assertEqual(c['state'], 'TRANSECT')
                    self.assertEqual(c['pitch'], 0.0)
                    self.assertEqual(c['speed'], 0.8)
                    self.assertEqual(c['in_leg'], 0)
                    self.assertNotIn('event', c)        # no flip events

    def test_trigger_fires_from_transect(self):
        for pattern in self.PATTERNS:
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                prev = None
                for _ in range(5):
                    prev = self.tick(s, depth=50.0)
                self.assertEqual(prev['state'], 'TRANSECT')
                c = self.tick(s, depth=55.0, count=1)
                self.assertEqual(c['state'], 'HOCKEY_STOP')
                self.assertTrue(c['event'].startswith('trigger'))

    def _run_until_transect(self, s, depth, count=0, limit=200):
        """Tick until TRANSECT; return the states seen (TRANSECT last)."""
        states = []
        t0 = self.clock.t
        while True:
            c = self.tick(s, depth=depth, count=count)
            states.append(c['state'])
            if c['state'] == 'TRANSECT':
                return states, c
            self.assertLess(self.clock.t - t0, limit)   # guard: it must come back

    def test_stop_hold_returns_to_transect(self):
        s = self.make('stop')
        self.run_to_trigger(s)
        states, c = self._run_until_transect(s, depth=80.0)
        self.assertIn('STOP_HOLD', states)               # guard: the hold ran
        self.assertEqual(states[-2], 'STOP_HOLD')
        self.assertIn('resume transect', c['event'])
        c = self.tick(s, depth=80.0)
        self.assertEqual((c['state'], c['pitch'], c['speed']), ('TRANSECT', 0.0, 0.8))

    def test_leg_timeout_returns_to_transect(self):
        for pattern in ('straight', 'circle', 'spiral'):
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                self.run_to_trigger(s)
                states, c = self._run_until_transect(s, depth=80.0)
                self.assertEqual(states[-2], 'LEG')      # guard: came from a leg
                self.assertIn('no detections for 30s', c['event'])
                c = self.tick(s, depth=80.0)
                self.assertEqual((c['state'], c['pitch'], c['speed']), ('TRANSECT', 0.0, 0.8))

    def test_max_leg_cap_returns_to_transect(self):
        # 15 s cap; a detection on every tick, so the 30 s timeout never fires
        for pattern in ('straight', 'circle', 'spiral'):
            with self.subTest(pattern=pattern):
                s = self.make(pattern, max_leg_minutes=0.25)
                self.run_to_trigger(s)
                states, c = self._run_until_transect(s, depth=80.0, count=1)
                self.assertEqual(states[-2], 'LEG')      # guard: came from a leg
                self.assertIn('max leg duration', c['event'])   # guard: the cap path
                c = self.tick(s, depth=80.0)
                self.assertEqual((c['state'], c['pitch'], c['speed']), ('TRANSECT', 0.0, 0.8))

    def test_no_yoyo_state_in_a_full_dive(self):
        for pattern in self.PATTERNS:
            with self.subTest(pattern=pattern):
                s = self.make(pattern)
                self.run_to_trigger(s)
                states, _ = self._run_until_transect(s, depth=80.0)
                states += [self.tick(s, depth=d)['state'] for d in (0.3, 150.0, 50.0)]
                self.assertIn(states[0], ('HOCKEY_STOP', 'STOP_HOLD', 'LEG'))  # guard
                self.assertFalse([x for x in states if 'YOYO' in x], states)
                self.assertEqual(set(states) - {'HOCKEY_STOP', 'STOP_HOLD', 'LEG', 'TRANSECT'},
                                 set())

    def test_sends_no_go_down_flag(self):
        self.assertIs(HockeyStopStrategy.SENDS_GO_DOWN, False)


class TestOtherStrategiesPublishNoLegDepth(unittest.TestCase):
    """Strategies without in_leg must not get _.InLeg / _.LegDepth."""

    def setUp(self):
        import yaml
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = FakeClock(9000.0)
        patch_clocks(self, self.clock)
        # time.time() drives the processor's publish rate limit
        patcher = mock.patch('backseat_app.processing.time.time', self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        with open(os.path.join(_repo, 'backseat_app', 'config', 'app_cfg.yaml')) as f:
            self.base_cfg = yaml.safe_load(f)

    def _slates(self, name):
        cfg = dict(self.base_cfg)
        cfg.update({'telemetry_dir': self._tmp.name, 'active_strategy': name,
                    'state_syslog_interval_s': 0})
        proc = BackseatProcessor(None, cfg)
        proc.syslog = _FakeSyslog()
        proc.publisher = _RecordingPublisher()
        out = []
        for i, depth in enumerate((30.0, 40.0, 50.0)):
            self.clock.t += 1.0
            proc._accum_counts = {TARGET: 5 if i == 1 else 0}
            cmds = proc.handle_vehicle_state(depth)
            self.assertIsNone(cmds.get('in_leg'))         # guard: no in_leg key
            self.assertIn('_.GoDown', proc.publisher.vars)  # guard: a slate went out
            out.append(dict(proc.publisher.vars))
        return out

    def test_expanding_donut_publishes_no_leg_depth(self):
        for v in self._slates('expanding_donut'):
            self.assertNotIn('_.LegDepth', v)
            self.assertNotIn('_.InLeg', v)

    def test_adaptive_yoyo_publishes_no_leg_depth(self):
        for v in self._slates('adaptive_yoyo'):
            self.assertNotIn('_.LegDepth', v)
            self.assertNotIn('_.InLeg', v)

    def test_circle_hotspot_publishes_no_leg_depth(self):
        for v in self._slates('circle_hotspot'):
            self.assertNotIn('_.LegDepth', v)
            self.assertNotIn('_.InLeg', v)


class _RecordingPublisher:
    def __init__(self):
        self.vars = {}
        self.n_published = 0

    def clear_msg(self):
        self.vars = {}

    def add_variable(self, name, value, unit):
        self.vars[name] = value

    def timestamp(self, *a):
        pass

    def publish(self, *a):
        self.n_published += 1


class _FakeSyslog:
    def publish_syslog(self, priority='INFO', msg=''):
        pass


class TestProcessorPath(unittest.TestCase):
    """Mission-config enum decode and the published slate, via BackseatProcessor."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = FakeClock(5000.0)
        self.wall = patch_clocks(self, self.clock)

    def _processor(self, pattern='circle'):
        cfg = hockey_cfg(pattern)
        cfg.update({
            'lcm_data_pub_channel': 'unused_test_channel',
            'telemetry_dir': self._tmp.name,
            'active_strategy': 'hockey_stop',
            'state_syslog_interval_s': 0,
        })
        proc = BackseatProcessor(None, cfg)
        proc.syslog = _FakeSyslog()
        proc.publisher = _RecordingPublisher()
        return proc

    @staticmethod
    def _knobs(pattern_id):
        return {
            'bs_strategy': 2,
            'bs_detection_threshold': 1,
            'bs_detection_max_gap_sec': 30,
            'bs_post_detection_pattern': pattern_id,
            'bs_leg_timeout_no_detection_sec': 30,
            'bs_spiral_growth_minutes': 5,
            'bs_max_leg_minutes': 0,
            'bs_min_depth_limit': 20,
            'bs_max_depth_limit': 100,
            # optional knobs too, so the call latches at once (no grace wait)
            'bs_leg_rudder_angle': 12,
            'bs_target_species': 0,
        }

    def test_frontseat_id_3_decodes_to_stop(self):
        proc = self._processor('circle')
        proc.apply_mission_config(self._knobs(3))
        self.assertTrue(proc._mission_cfg_latched)   # guard: the latch happened
        self.assertEqual(proc.cfg['hockey_stop']['post_detection_pattern'], 'stop')
        self.assertIsInstance(proc.strategy, HockeyStopStrategy)
        self.assertEqual(proc.strategy.post_detection_pattern, 'stop')

    def test_unknown_id_is_ignored(self):
        proc = self._processor('circle')
        proc.apply_mission_config(self._knobs(9))
        self.assertTrue(proc._mission_cfg_latched)
        self.assertEqual(proc.strategy.post_detection_pattern, 'circle')

    def test_slate_carries_zero_speed_and_rudder_during_hold(self):
        proc = self._processor('stop')
        published = []

        def step(depth, n):
            self.clock.t += 1.0
            proc._accum_counts = {TARGET: n} if n else {}
            cmds = proc.handle_vehicle_state(depth)
            published.append((cmds['state'], dict(proc.publisher.vars)))

        for _ in range(5):                 # arm delay
            step(50.0, 0)
        step(55.0, 1)
        for _ in range(20):
            step(55.0, 0)
        by_state = {}
        for state, v in published:
            by_state.setdefault(state, []).append(v)
        self.assertIn('STOP_HOLD', by_state)   # guard
        for v in by_state['STOP_HOLD']:
            self.assertEqual(v['_.speed_command'], 0.0)
            self.assertEqual(v['_.RudderCommand'], 0.0)
            self.assertEqual(v['_.InLeg'], 1)
            self.assertEqual(v['_.LegDepth'], 55.0)
        for v in by_state['HOCKEY_STOP']:
            self.assertEqual(v['_.speed_command'], -1.0)
            self.assertEqual(v['_.RudderCommand'], 0.0)
        for v in by_state['TRANSECT']:
            self.assertEqual(v['_.speed_command'], 0.8)
            self.assertEqual(v['_.InLeg'], 0)
            # Pre-set during TRANSECT (was: not published). All TRANSECT ticks here
            # are at 50 m or 55 m, inside the [20, 100] band.
            self.assertIn(v['_.LegDepth'], (50.0, 55.0))
        self.assertEqual(published[-1][0], 'TRANSECT')

    def test_stop_dive_slate_never_has_go_down(self):
        proc = self._processor('stop')
        states = []
        for k in range(32):     # arm delay, trigger at k=5, brake, hold, resume, transect
            self.clock.t += 1.0
            proc._accum_counts = {TARGET: 1} if k == 5 else {}
            cmds = proc.handle_vehicle_state(55.0)
            states.append(cmds['state'])
            self.assertEqual(proc.publisher.n_published, k + 1)   # guard: a slate went out
            self.assertIn('_.InLeg', proc.publisher.vars)
            self.assertNotIn('_.GoDown', proc.publisher.vars)
        # guard: every phase ran, and the search resumed
        self.assertEqual(states[0], 'TRANSECT')
        self.assertIn('HOCKEY_STOP', states)
        self.assertIn('STOP_HOLD', states)
        self.assertEqual(states[-1], 'TRANSECT')

    def _transect_slates(self, pattern):
        proc = self._processor(pattern)
        slates = []
        for depth in (50.0, 52.0, 54.0):
            self.clock.t += 1.0
            cmds = proc.handle_vehicle_state(depth)
            self.assertEqual(cmds['state'], 'TRANSECT')   # guard
            self.assertEqual(proc.publisher.n_published, len(slates) + 1)  # guard: a slate went out
            self.assertNotIn('_.GoDown', proc.publisher.vars)
            slates.append(dict(proc.publisher.vars))
        return slates

    def test_stop_first_slate_with_detection_stays_in_transect(self):
        proc = self._processor('stop')
        self.clock.t += 1.0
        proc._accum_counts = {TARGET: 3}
        cmds = proc.handle_vehicle_state(55.0)
        self.assertEqual(cmds['state'], 'TRANSECT')
        v = proc.publisher.vars
        self.assertEqual(v['_.InLeg'], 0)
        self.assertEqual(v['_.RudderCommand'], 0.0)
        self.assertEqual(v['_.LegDepth'], 55.0)   # pre-set (was: not published)

    def test_first_slate_with_detection_presets_leg_depth_all_patterns(self):
        for pattern in ('straight', 'circle', 'spiral'):
            with self.subTest(pattern=pattern):
                proc = self._processor(pattern)
                for k in range(6):                     # F .. F+5, each with a detection
                    self.clock.t += 1.0
                    proc._accum_counts = {TARGET: 3}
                    cmds = proc.handle_vehicle_state(150.0)
                    v = proc.publisher.vars
                    self.assertEqual(proc.publisher.n_published, k + 1)  # guard: a slate went out
                    self.assertNotIn('_.GoDown', v)
                    self.assertEqual(v['_.LegDepth'], 100.0)
                    if k < 5:
                        self.assertNotEqual(cmds['state'], 'HOCKEY_STOP')
                        self.assertEqual(v['_.InLeg'], 0)
                    else:
                        self.assertEqual(cmds['state'], 'HOCKEY_STOP')
                        self.assertEqual(v['_.InLeg'], 1)

    def test_transect_publishes_leg_depth_with_inleg_zero(self):
        for pattern in ('stop', 'circle'):
            with self.subTest(pattern=pattern):
                proc = self._processor(pattern)
                for k, (depth, expected) in enumerate(((50.0, 50.0), (57.3, 57.3),
                                                       (150.0, 100.0), (5.0, 20.0))):
                    self.clock.t += 1.0
                    cmds = proc.handle_vehicle_state(depth)
                    self.assertEqual(cmds['state'], 'TRANSECT')
                    v = proc.publisher.vars
                    self.assertEqual(proc.publisher.n_published, k + 1)  # guard: a slate went out
                    self.assertNotIn('_.GoDown', v)
                    self.assertEqual(v['_.InLeg'], 0)
                    self.assertEqual(v['_.LegDepth'], expected)

    def test_stop_pattern_transect_publishes_rudder_zero(self):
        for v in self._transect_slates('stop'):
            self.assertIn('_.RudderCommand', v)
            self.assertEqual(v['_.RudderCommand'], 0.0)

    def test_circle_pattern_transect_publishes_hockey_rudder(self):
        for v in self._transect_slates('circle'):
            self.assertEqual(v['_.RudderCommand'], 30.0)


if __name__ == '__main__':
    unittest.main()
