import os
import sys
import unittest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, os.path.join(_repo, 'tools'))
import sim_detection_scenario as s  # noqa: E402


class TestLoadScenario(unittest.TestCase):
    def test_default_scenario_has_four_named_steps(self):
        steps = s.load_scenario(None)
        names = [st['name'] for st in steps]
        self.assertEqual(
            names, ['baseline', 'target_acquired', 'signal_fading', 'target_lost'])

    def test_default_target_acquired_is_ten_minutes_high_signal(self):
        step = s.load_scenario(None)[1]
        self.assertEqual(step['duration_s'], 600)
        self.assertEqual(step['signal'], 40)

    def test_default_is_deep_copied_not_shared(self):
        s.load_scenario(None)[0]['signal'] = 999
        self.assertEqual(s.load_scenario(None)[0]['signal'], 0)

    def test_yaml_override_parses(self):
        import tempfile
        y = "- {name: t, duration_s: 5, signal: 3, brief: b, expected: e}\n"
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            f.write(y)
            path = f.name
        steps = s.load_scenario(path)
        os.unlink(path)
        self.assertEqual(steps[0]['name'], 't')
        self.assertEqual(steps[0]['duration_s'], 5)

    def test_step_without_signal_or_counts_raises(self):
        import tempfile
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            f.write("- {name: bad, duration_s: 5, brief: b, expected: e}\n")
            path = f.name
        with self.assertRaises(ValueError):
            s.load_scenario(path)
        os.unlink(path)

    def test_non_list_yaml_raises(self):
        import tempfile
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            f.write("name: not-a-list\n")
            path = f.name
        with self.assertRaises(ValueError):
            s.load_scenario(path)
        os.unlink(path)


class TestResolvers(unittest.TestCase):
    TP = ['Apolemia', 'nectosome']

    def test_signal_applies_to_all_target_priorities(self):
        step = {'name': 'x', 'duration_s': 1, 'signal': 7}
        self.assertEqual(s.resolve_counts(step, self.TP),
                         {'Apolemia': 7, 'nectosome': 7})

    def test_zero_signal_yields_zero_for_each_class(self):
        step = {'name': 'x', 'duration_s': 1, 'signal': 0}
        self.assertEqual(s.resolve_counts(step, self.TP),
                         {'Apolemia': 0, 'nectosome': 0})

    def test_explicit_counts_override_signal(self):
        step = {'name': 'x', 'duration_s': 1, 'signal': 7,
                'counts': {'Apolemia': 3}}
        self.assertEqual(s.resolve_counts(step, self.TP), {'Apolemia': 3})

    def test_expected_dict_picks_strategy(self):
        step = {'expected': {'transect': 'do T', 'adaptive_yoyo': 'do Y'}}
        self.assertEqual(s.resolve_expected(step, 'transect'), 'do T')

    def test_expected_string_returned_as_is(self):
        self.assertEqual(s.resolve_expected({'expected': 'flat'}, 'transect'),
                         'flat')

    def test_expected_missing_strategy_key_is_generic(self):
        step = {'expected': {'transect': 'do T'}}
        self.assertEqual(s.resolve_expected(step, 'circle_hotspot'), 'see brief')

    def test_format_brief(self):
        step = {'name': 'acq', 'brief': 'high sig', 'expected': 'circle'}
        self.assertEqual(s.format_brief(step, 'circle_hotspot'),
                         'INJECT[acq]: high sig — EXPECT: circle')

    def test_synth_frame_count_rounds_and_floors_at_one(self):
        self.assertEqual(s.synth_frame_count(1.0, 10.0), 10)
        self.assertEqual(s.synth_frame_count(2.0, 5.0), 10)
        self.assertEqual(s.synth_frame_count(1.0, 0.1), 1)  # never zero


class TestBuilders(unittest.TestCase):
    def test_per_class_count_roundtrip(self):
        from mwt import per_class_count_t
        msg = s.build_per_class_count({'Apolemia': 5, 'nectosome': 0}, 1.0, 123)
        got = per_class_count_t.decode(msg.encode())
        self.assertEqual(got.timestamp, 123)
        self.assertAlmostEqual(got.inference_hz, 1.0, places=5)
        self.assertEqual(got.num_classes, 2)
        self.assertEqual({cc.class_name: cc.count for cc in got.class_counts},
                         {'Apolemia': 5, 'nectosome': 0})

    def test_detection_status_drops_zero_counts(self):
        from mwt import detection_status_t
        msg = s.build_detection_status({'Apolemia': 5, 'nectosome': 0}, 9, 123)
        got = detection_status_t.decode(msg.encode())
        self.assertEqual(got.frame_count, 9)
        self.assertEqual(got.num_classes, 1)  # zero-count class dropped
        self.assertEqual(got.class_counts[0].class_name, 'Apolemia')
        self.assertEqual(got.class_counts[0].count, 5)


class TestRunScenario(unittest.TestCase):
    def _fake_clock(self):
        t = {'now': 0.0}

        def now_fn():
            return t['now']

        def sleep_fn(sec):
            t['now'] += sec
        return now_fn, sleep_fn

    def test_one_step_sequence_and_counts(self):
        steps = [{'name': 'acq', 'duration_s': 4, 'signal': 40,
                  'brief': 'b', 'expected': 'e'}]
        syslogs, counts_calls, status_calls = [], [], []
        now_fn, sleep_fn = self._fake_clock()
        s.run_scenario(
            steps, 'circle_hotspot', ['Apolemia'],
            publish_rate_hz=1.0, status_interval_s=2.0,
            emit_syslog=syslogs.append,
            emit_count=lambda c, t: counts_calls.append((dict(c), t)),
            emit_status=lambda c, fc, t: status_calls.append((fc, t)),
            sleep_fn=sleep_fn, now_fn=now_fn, loop=False)
        # exactly one IMPORTANT brief for the step
        self.assertEqual(syslogs, ['INJECT[acq]: b — EXPECT: e'])
        # 4 count ticks at 1 Hz for a 4 s step
        self.assertEqual(len(counts_calls), 4)
        self.assertEqual(counts_calls[0][0], {'Apolemia': 40})
        # status emitted ~every 2 s -> 2 times, frame_count = 1Hz*2s = 2
        self.assertEqual(len(status_calls), 2)
        self.assertEqual(status_calls[0][0], 2)

    def test_stop_halts_promptly(self):
        steps = [{'name': 'x', 'duration_s': 1000, 'signal': 1,
                  'brief': 'b', 'expected': 'e'}]
        ticks = {'n': 0}

        def stop():
            ticks['n'] += 1
            return ticks['n'] > 3
        now_fn, sleep_fn = self._fake_clock()
        s.run_scenario(
            steps, 'transect', ['Apolemia'], 1.0, 2.0,
            emit_syslog=lambda *_: None,
            emit_count=lambda *_: None,
            emit_status=lambda *_: None,
            sleep_fn=sleep_fn, now_fn=now_fn, loop=True, stop=stop)
        self.assertLessEqual(ticks['n'], 5)  # returned soon after stop went True


class TestArgParser(unittest.TestCase):
    def test_requires_strategy(self):
        p = s.build_arg_parser()
        with self.assertRaises(SystemExit):
            p.parse_args([])  # --strategy required

    def test_loop_default_true_and_once_flips_it(self):
        p = s.build_arg_parser()
        self.assertTrue(p.parse_args(['--strategy', 'transect']).loop)
        self.assertFalse(
            p.parse_args(['--strategy', 'transect', '--once']).loop)

    def test_strategy_choices_enforced(self):
        p = s.build_arg_parser()
        with self.assertRaises(SystemExit):
            p.parse_args(['--strategy', 'nope'])


class TestLauncher(unittest.TestCase):
    def test_launcher_passes_no_ptvr_to_backseat(self):
        # The scenario test must NOT start the camera/detector pipeline. The
        # backseat launches ptvr_app_cmd (run_sensors.sh) unless
        # --no-ptvr is passed, so the launcher must pass it.
        path = os.path.join(_repo, 'scripts', 'run_backseat_scenario.sh')
        with open(path) as f:
            launcher = f.read()
        backseat_lines = [ln for ln in launcher.splitlines()
                          if 'backseat_app/main.py' in ln]
        self.assertTrue(backseat_lines,
                        'no backseat_app/main.py invocation found in launcher')
        self.assertTrue(all('--no-ptvr' in ln for ln in backseat_lines),
                        'backseat must be launched with --no-ptvr')

    def test_launcher_sim_depth_flag_consumed_not_forwarded(self):
        # --sim-depth is a launcher-only flag (starts a bench depth source); it
        # must NOT be forwarded to the scenario player, which would reject it.
        path = os.path.join(_repo, 'scripts', 'run_backseat_scenario.sh')
        with open(path) as f:
            launcher = f.read()
        self.assertIn('--sim-depth', launcher)
        self.assertIn('tools/sim_frontseat.py', launcher)
        player_lines = [ln for ln in launcher.splitlines()
                        if 'sim_detection_scenario.py' in ln]
        self.assertTrue(player_lines, 'no scenario-player invocation found')
        # The player must receive the FILTERED args array, not raw "$@" (which
        # would forward --sim-depth to it).
        self.assertTrue(all('"$@"' not in ln for ln in player_lines),
                        'player must get filtered PLAYER_ARGS, not raw "$@"')


if __name__ == '__main__':
    unittest.main()
