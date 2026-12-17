"""tools/sim_frontseat.py --replay: replay a recorded dive CSV onto the Universal channel.

No real LCM bus and no real sleeping: the publish function, the clock and the sleep
are injected. One test encodes through LcmPublisher into a fake lc object and
decodes the bytes with the LrauvLcmMessage type the backseat uses.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for _p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'tools')):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import sim_frontseat as sf  # noqa: E402
from LCM.HandlerBase import LcmHandlerBase  # noqa: E402
from lrauv.LCM.Publisher import LcmPublisher  # noqa: E402

T0 = 1793920440.0  # 2026-11-06T01:14:00Z

CSV_TEXT = (
    '# source: test.nc4\n'
    '# sha256: 00\n'
    '# units: t=epoch s, depth=meter, latitude=degree, longitude=degree, '
    'platform_rudder_angle=radian, platform_elevator_angle=radian\n'
    't,depth,latitude,longitude,platform_rudder_angle,platform_elevator_angle\n'
    '{:.3f},20.5,36.703189,-122.034382,0.1,\n'
    '{:.3f},20.75,36.703190,-122.034381,0.1,-0.05\n'
    '{:.3f},21.0,36.703191,-122.034380,0.2,-0.05\n'
    '{:.3f},21.25,36.703192,-122.034379,0.2,0.15\n'
    '{:.3f},21.5,36.703193,-122.034378,-0.1,0.15\n'
).format(T0, T0 + 0.5, T0 + 1.0, T0 + 1.5, T0 + 2.0)


class FakeClock(object):
    """Monotonic clock that advances only when sleep() is called (or advance())."""

    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, d):
        assert d > 0, 'sleep called with non-positive {}'.format(d)
        self.sleeps.append(d)
        self.now += d

    def advance(self, d):
        self.now += d


class Recorder(object):
    def __init__(self, clock=None, cost=0.0):
        self.calls = []
        self.clock = clock
        self.cost = cost

    def __call__(self, values, epoch_ms):
        self.calls.append({'values': list(values), 'ms': epoch_ms,
                           'at': self.clock.now if self.clock else None})
        if self.clock and self.cost:
            self.clock.advance(self.cost)
        return True


class FakeLc(object):
    def __init__(self):
        self.sent = []

    def publish(self, channel, data):
        self.sent.append((channel, data))


class _CsvBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, 'replay.csv')
        with open(self.path, 'w') as f:
            f.write(CSV_TEXT)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, text):
        p = os.path.join(self.tmp, 'other.csv')
        with open(p, 'w') as f:
            f.write(text)
        return p


class TestReadReplayCsv(_CsvBase):
    def test_skips_comments_and_reads_all_rows(self):
        rows = sf.read_replay_csv(self.path)
        self.assertEqual(len(rows), 5)
        self.assertAlmostEqual(rows[0][0], T0, places=3)
        self.assertAlmostEqual(rows[-1][0], T0 + 2.0, places=3)

    def test_values_names_and_units(self):
        t, values = sf.read_replay_csv(self.path)[1]
        self.assertEqual(values, [
            ('depth', 20.75, 'meter'),
            ('latitude', 36.703190, 'degree'),
            ('longitude', -122.034381, 'degree'),
            ('platform_rudder_angle', 0.1, 'radian'),
            ('platform_elevator_angle', -0.05, 'radian'),
        ])

    def test_blank_value_is_skipped(self):
        _, values = sf.read_replay_csv(self.path)[0]
        names = [v[0] for v in values]
        self.assertNotIn('platform_elevator_angle', names)
        self.assertEqual(len(values), 4)

    def test_columns_found_by_header_name_not_position(self):
        p = self.write(
            '# reordered with an extra column\n'
            'note,platform_rudder_angle,t,extra,depth\n'
            'a,0.3,{:.3f},99,12.0\n'
            'b,,{:.3f},98,13.0\n'.format(T0, T0 + 0.5))
        rows = sf.read_replay_csv(p)
        self.assertEqual(rows[0][1], [('depth', 12.0, 'meter'),
                                      ('platform_rudder_angle', 0.3, 'radian')])
        self.assertEqual(rows[1][1], [('depth', 13.0, 'meter')])

    def test_missing_t_column_raises(self):
        p = self.write('depth,latitude\n1,2\n')
        with self.assertRaises(ValueError):
            sf.read_replay_csv(p)

    def test_no_known_variable_column_raises(self):
        p = self.write('t,foo\n{:.3f},1\n'.format(T0))
        with self.assertRaises(ValueError):
            sf.read_replay_csv(p)

    def test_non_increasing_t_raises(self):
        p = self.write('t,depth\n{0:.3f},1\n{0:.3f},2\n'.format(T0))
        with self.assertRaises(ValueError):
            sf.read_replay_csv(p)

    def test_non_finite_t_raises_naming_the_row(self):
        for bad in ('nan', 'inf', '-inf'):
            p = self.write('t,depth\n{:.3f},1\n{},2\n'.format(T0, bad))
            with self.assertRaises(ValueError) as cm:
                sf.read_replay_csv(p)
            self.assertIn('line 3', str(cm.exception), bad)

    def test_non_numeric_t_raises_naming_the_row(self):
        p = self.write('t,depth\n{:.3f},1\nabc,2\n'.format(T0))
        with self.assertRaises(ValueError) as cm:
            sf.read_replay_csv(p)
        self.assertIn('line 3', str(cm.exception))

    def test_empty_file_raises(self):
        p = self.write('# only a comment\n')
        with self.assertRaises(ValueError):
            sf.read_replay_csv(p)


class TestSelectWindow(_CsvBase):
    def test_start_offset_and_duration(self):
        rows = sf.read_replay_csv(self.path)
        w = sf.select_window(rows, start_offset=0.5, duration=1.0)
        self.assertEqual([round(r[0] - T0, 3) for r in w], [0.5, 1.0, 1.5])

    def test_defaults_keep_all(self):
        rows = sf.read_replay_csv(self.path)
        self.assertEqual(sf.select_window(rows), rows)

    def test_offset_past_end_is_empty(self):
        rows = sf.read_replay_csv(self.path)
        self.assertEqual(sf.select_window(rows, start_offset=100.0), [])


class TestRunReplay(_CsvBase):
    def setUp(self):
        super(TestRunReplay, self).setUp()
        self.rows = sf.read_replay_csv(self.path)

    def _run(self, speed=1.0, timestamps='recorded', cost=0.0, wall=None, rows=None):
        fc = FakeClock()
        rec = Recorder(fc, cost)
        n = sf.run_replay(rows or self.rows, rec, speed=speed, timestamps=timestamps,
                          clock=fc.clock, sleep=fc.sleep,
                          wall_time=wall or (lambda: 1.7e9), log=None)
        return n, rec, fc

    def test_one_publish_per_row(self):
        n, rec, _ = self._run()
        self.assertEqual(n, 5)
        self.assertEqual(len(rec.calls), 5)

    def test_pacing_speed_1(self):
        _, rec, fc = self._run(speed=1.0)
        offsets = [round(c['at'] - 1000.0, 9) for c in rec.calls]
        self.assertEqual(offsets, [0.0, 0.5, 1.0, 1.5, 2.0])
        self.assertAlmostEqual(sum(fc.sleeps), 2.0, places=9)

    def test_pacing_speed_10(self):
        _, rec, fc = self._run(speed=10.0)
        offsets = [round(c['at'] - 1000.0, 9) for c in rec.calls]
        self.assertEqual(offsets, [0.0, 0.05, 0.10, 0.15, 0.20])
        self.assertAlmostEqual(sum(fc.sleeps), 0.2, places=9)

    def test_no_drift_when_publish_takes_time(self):
        # each publish costs 0.1 s; schedule is anchored to the start, so the
        # publishes still land on 0.5 s multiples (sleeping 0.4 s, not 0.5 s)
        _, rec, fc = self._run(speed=1.0, cost=0.1)
        offsets = [round(c['at'] - 1000.0, 9) for c in rec.calls]
        self.assertEqual(offsets, [0.0, 0.5, 1.0, 1.5, 2.0])
        self.assertEqual([round(d, 9) for d in fc.sleeps], [0.4, 0.4, 0.4, 0.4])

    def test_behind_schedule_does_not_sleep(self):
        # publish costs longer than the row spacing: never a negative/zero sleep
        _, rec, fc = self._run(speed=1.0, cost=0.7)
        self.assertEqual(fc.sleeps, [])  # FakeClock asserts d > 0 if called
        self.assertEqual(len(rec.calls), 5)

    def test_recorded_timestamps(self):
        _, rec, _ = self._run(timestamps='recorded')
        self.assertEqual([c['ms'] for c in rec.calls],
                         [int(round((T0 + k * 0.5) * 1000)) for k in range(5)])

    def test_wall_timestamps(self):
        wall = iter([1.7e9 + 0.000, 1.7e9 + 0.5, 1.7e9 + 1.0, 1.7e9 + 1.5, 1.7e9 + 2.0])
        _, rec, _ = self._run(timestamps='wall', wall=lambda: next(wall))
        self.assertEqual([c['ms'] for c in rec.calls],
                         [1700000000000, 1700000000500, 1700000001000,
                          1700000001500, 1700000002000])

    def test_wall_timestamps_strictly_increase_on_a_coarse_clock(self):
        # at high speed time.time() may not advance between publishes
        _, rec, _ = self._run(speed=1000.0, timestamps='wall', wall=lambda: 1.7e9)
        ms = [c['ms'] for c in rec.calls]
        self.assertEqual(len(ms), 5)
        self.assertTrue(all(b > a for a, b in zip(ms, ms[1:])), ms)

    def test_recorded_sub_ms_rows_strictly_increase(self):
        rows = [(T0 + 0.0001, [('depth', 1.0, 'meter')]),
                (T0 + 0.0003, [('depth', 2.0, 'meter')]),
                (T0 + 0.0004, [('depth', 3.0, 'meter')])]
        _, rec, _ = self._run(rows=rows)
        ms = [c['ms'] for c in rec.calls]
        self.assertEqual(len(ms), 3)
        self.assertTrue(all(b > a for a, b in zip(ms, ms[1:])), ms)

    def test_values_passed_through_with_blanks_skipped(self):
        _, rec, _ = self._run()
        self.assertEqual([v[0] for v in rec.calls[0]['values']],
                         ['depth', 'latitude', 'longitude', 'platform_rudder_angle'])
        self.assertEqual(rec.calls[4]['values'][4], ('platform_elevator_angle', 0.15, 'radian'))

    def test_bad_speed_raises(self):
        for sp in (0.0, -1.0, float('inf'), float('nan')):
            with self.assertRaises(ValueError, msg=sp):
                self._run(speed=sp)

    def test_progress_log_every_n_rows(self):
        fc = FakeClock()
        lines = []
        sf.run_replay(self.rows, Recorder(), speed=1.0, clock=fc.clock, sleep=fc.sleep,
                      log=lines.append, log_every=2)
        self.assertEqual(len(lines), 2)  # after rows 2 and 4


class TestLcmRoundTrip(_CsvBase):
    def test_decoded_message_matches_row(self):
        lc = FakeLc()
        pub = LcmPublisher(lc, source_id=1)
        publish = sf.make_lcm_publish(pub)
        rows = sf.read_replay_csv(self.path)
        fc = FakeClock()
        sf.run_replay(rows, publish, speed=1.0, clock=fc.clock, sleep=fc.sleep, log=None)
        self.assertEqual(len(lc.sent), 5)
        self.assertTrue(all(ch == 'Universal' for ch, _ in lc.sent))

        h = LcmHandlerBase()
        msg = h.decode(lc.sent[1][1])
        self.assertEqual(msg.epochMillisec, int(round((T0 + 0.5) * 1000)))
        self.assertEqual(h.get_timestamp_sec(msg), T0 + 0.5)
        got = {}
        for name in h.get_item_names(msg):
            item = h.get_variable(name, msg)
            got[name] = (item.data[0], item.unit)
        self.assertEqual(got, {
            'depth': (20.75, 'meter'),
            'latitude': (36.703190, 'degree'),
            'longitude': (-122.034381, 'degree'),
            'platform_rudder_angle': (0.1, 'radian'),
            'platform_elevator_angle': (-0.05, 'radian'),
        })

        # first row: blank elevator is absent from the message
        first = h.decode(lc.sent[0][1])
        self.assertNotIn('platform_elevator_angle', h.get_item_names(first))
        self.assertIn('depth', h.get_item_names(first))

        stamps = [h.decode(d).epochMillisec for _, d in lc.sent]
        self.assertTrue(all(b > a for a, b in zip(stamps, stamps[1:])), stamps)


class TestReplayMain(_CsvBase):
    def _main(self, extra, sleep=None):
        fc = FakeClock()
        lc = FakeLc()
        out = io.StringIO()
        args = sf.parse_args(['--replay', self.path] + extra)
        rc = sf.replay_main(args, lc, clock=fc.clock, sleep=sleep or fc.sleep,
                            wall_time=lambda: 1.7e9, out=out)
        return rc, lc, out.getvalue(), fc

    def test_runs_window_and_exits_zero(self):
        rc, lc, text, fc = self._main(['--speed', '10', '--start-offset', '0.5',
                                       '--duration', '1', '--quiet'])
        self.assertEqual(rc, 0)
        self.assertEqual(len(lc.sent), 3)
        h = LcmHandlerBase()
        self.assertEqual(h.decode(lc.sent[0][1]).epochMillisec,
                         int(round((T0 + 0.5) * 1000)))
        self.assertAlmostEqual(sum(fc.sleeps), 0.1, places=9)
        self.assertIn('3 rows', text)
        self.assertIn('speed 10', text)

    def test_wall_timestamps_option(self):
        rc, lc, _, _ = self._main(['--timestamps', 'wall', '--quiet'])
        self.assertEqual(rc, 0)
        h = LcmHandlerBase()
        self.assertEqual(h.decode(lc.sent[0][1]).epochMillisec, 1700000000000)

    def test_empty_window_is_error(self):
        rc, lc, text, _ = self._main(['--start-offset', '100', '--quiet'])
        self.assertNotEqual(rc, 0)
        self.assertEqual(lc.sent, [])

    def test_ctrl_c_stops_cleanly(self):
        calls = []

        def sleep(d):
            calls.append(d)
            if len(calls) == 2:
                raise KeyboardInterrupt
        rc, lc, text, _ = self._main(['--quiet'], sleep=sleep)
        self.assertEqual(rc, 130)
        self.assertEqual(len(lc.sent), 2)
        self.assertIn('stopped', text)

    def test_ctrl_c_during_csv_read_stops_cleanly(self):
        orig = sf.read_replay_csv

        def boom(path):
            raise KeyboardInterrupt
        sf.read_replay_csv = boom
        try:
            rc, lc, text, _ = self._main(['--quiet'])
        finally:
            sf.read_replay_csv = orig
        self.assertEqual(rc, 130)
        self.assertEqual(lc.sent, [])
        self.assertIn('stopped', text)

    def test_ctrl_c_during_startup_stops_cleanly(self):
        # interrupt while building the publisher, before any row is sent
        orig = sf.make_lcm_publish

        def boom(pub, channel=sf.REPLY_CHANNEL):
            raise KeyboardInterrupt
        sf.make_lcm_publish = boom
        try:
            rc, lc, text, _ = self._main(['--quiet'])
        finally:
            sf.make_lcm_publish = orig
        self.assertEqual(rc, 130)
        self.assertEqual(lc.sent, [])
        self.assertIn('stopped', text)

    def test_non_finite_speed_refused(self):
        for sp in ('inf', 'nan', '0', '-1'):
            rc, lc, text, _ = self._main(['--speed', sp, '--quiet'])
            self.assertEqual(rc, 2, sp)
            self.assertEqual(lc.sent, [], sp)
            self.assertIn('speed', text, sp)

    def test_speed_above_one_warns_about_tick_throttle(self):
        _, _, text, _ = self._main(['--speed', '10', '--quiet'])
        self.assertIn('strategy_tick_hz', text)
        _, _, text1, _ = self._main(['--speed', '1', '--quiet'])
        self.assertNotIn('strategy_tick_hz', text1)

    def test_duration_zero_is_one_row_snapshot(self):
        rc, lc, _, _ = self._main(['--start-offset', '1', '--duration', '0', '--quiet'])
        self.assertEqual(rc, 0)
        self.assertEqual(len(lc.sent), 1)
        self.assertEqual(LcmHandlerBase().decode(lc.sent[0][1]).epochMillisec,
                         int(round((T0 + 1.0) * 1000)))


ISOLATED = 'udpm://239.255.76.99:7999?ttl=0'
VEHICLE = 'udpm://239.255.76.67:7667?ttl=1'


class TestBusGuard(unittest.TestCase):
    """Replay must not reach the vehicle bus by accident (pure functions, no sockets)."""

    def test_unset_or_empty_url_refused_in_replay(self):
        for url in (None, '', '   '):
            self.assertIsNotNone(sf.bus_refusal(url, replay=True), repr(url))

    def test_vehicle_group_refused_regardless_of_query(self):
        for url in ('udpm://239.255.76.67:7667?ttl=0',
                    'udpm://239.255.76.67:7667?ttl=1',
                    'udpm://239.255.76.67:7667?recv_buf_size=2097152',
                    'udpm://239.255.76.67:7667',
                    'UDPM://239.255.76.67:7667?ttl=0',
                    'udpm://239.255.76.67',        # lcm default port 7667
                    'udpm://'):                    # lcm default group and port
            msg = sf.bus_refusal(url, replay=True)
            self.assertIsNotNone(msg, url)
            self.assertIn('--allow-vehicle-bus', msg)

    def test_non_canonical_vehicle_spellings_refused(self):
        # LCM parses the host with inet_aton and the port with strtol(.., 0):
        # every one of these reaches 239.255.76.67:7667
        for url in ('udpm://0xefff4c43:7667',
                    'udpm://0357.0377.0114.0103:7667',
                    'udpm://239.16731203:7667',
                    'udpm://239.255.76.67:0x1df3',
                    'udpm://239.255.76.67:016763'):
            msg = sf.bus_refusal(url, replay=True)
            self.assertIsNotNone(msg, url)
            self.assertIn('--allow-vehicle-bus', msg)

    def test_non_canonical_isolated_spellings_refused(self):
        for url in ('udpm://239.255.076.99:7999?ttl=0',   # leading zero octet
                    'udpm://239.255.76.99:07999?ttl=0',   # leading zero port
                    'udpm://239.255.76.99:7999/?ttl=0',   # trailing slash
                    'udpm://239.255.76.256:7999',         # octet > 255
                    'udpm://239.255.76.99:70000',         # port > 65535
                    'udpm://239.255.76.99:0',
                    'udpm://239.255.76.99:',
                    'udpm://:7999',
                    'udpm:// 239.255.76.99:7999'):
            self.assertIsNotNone(sf.bus_refusal(url, replay=True), url)

    def test_non_udpm_provider_refused(self):
        for url in ('memq://', 'file:///tmp/x.lcmlog?mode=w', 'tcpq://localhost:7700',
                    '239.255.76.99:7999'):
            msg = sf.bus_refusal(url, replay=True)
            self.assertIsNotNone(msg, url)
            self.assertIn('--allow-vehicle-bus', msg)

    def test_allow_vehicle_bus_accepts_non_canonical(self):
        self.assertIsNone(sf.bus_refusal('udpm://0xefff4c43:7667', replay=True,
                                         allow_vehicle_bus=True))

    def test_explicit_empty_lcm_url_is_given_and_refused(self):
        env = {'LCM_DEFAULT_URL': ISOLATED}
        self.assertEqual(sf.resolve_lcm_url('', env), '')
        self.assertIsNotNone(sf.bus_refusal(sf.resolve_lcm_url('', env), replay=True))

    def test_allow_vehicle_bus_accepts_it(self):
        self.assertIsNone(sf.bus_refusal(VEHICLE, replay=True, allow_vehicle_bus=True))

    def test_isolated_bus_accepted(self):
        self.assertIsNone(sf.bus_refusal(ISOLATED, replay=True))
        self.assertIsNone(sf.bus_refusal('udpm://239.255.76.67:7999?ttl=0', replay=True))
        self.assertIsNone(sf.bus_refusal('udpm://239.255.76.99:7667?ttl=0', replay=True))
        self.assertIsNone(sf.bus_refusal('udpm://239.255.76.99:7999', replay=True))
        self.assertIsNone(sf.bus_refusal(
            'udpm://239.255.76.99:7999?ttl=0&recv_buf_size=2097152', replay=True))
        self.assertIsNone(sf.bus_refusal('udpm://10.0.0.1:1', replay=True))

    def test_sine_mode_not_refused(self):
        for url in (None, '', VEHICLE):
            self.assertIsNone(sf.bus_refusal(url, replay=False), repr(url))

    def test_lcm_url_overrides_env(self):
        env = {'LCM_DEFAULT_URL': VEHICLE}
        self.assertEqual(sf.resolve_lcm_url(ISOLATED, env), ISOLATED)
        self.assertEqual(sf.resolve_lcm_url(None, env), VEHICLE)
        self.assertEqual(sf.resolve_lcm_url(None, {}), '')

    def test_parse_vehicle_group(self):
        self.assertEqual(sf.udpm_group_port('udpm://239.255.76.67:7667?ttl=1'),
                         ('239.255.76.67', 7667))
        self.assertIsNone(sf.udpm_group_port('memq://'))
        self.assertIsNone(sf.udpm_group_port('udpm://0xefff4c43:7667'))
        self.assertEqual(sf.udpm_group_port('udpm://239.255.76.99'),
                         ('239.255.76.99', 7667))


class _LcmFactory(object):
    def __init__(self, stop=False):
        self.urls = []
        self.stop = stop

    def __call__(self, url):
        self.urls.append(url)
        if self.stop:
            raise _StopHere()
        return FakeLc()


class _StopHere(Exception):
    pass


class TestMainBusGuard(_CsvBase):
    def setUp(self):
        super(TestMainBusGuard, self).setUp()
        self._saved = os.environ.pop('LCM_DEFAULT_URL', None)
        # one row -> no sleep in the replay
        self.one = self.write('t,depth\n{:.3f},5.0\n'.format(T0))

    def tearDown(self):
        if self._saved is not None:
            os.environ['LCM_DEFAULT_URL'] = self._saved
        super(TestMainBusGuard, self).tearDown()

    def _main(self, argv, factory):
        out = io.StringIO()
        rc = sf.main(argv, lcm_factory=factory, out=out)
        return rc, out.getvalue()

    def test_replay_with_unset_url_exits_2_without_opening_lcm(self):
        f = _LcmFactory()
        rc, text = self._main(['--replay', self.one], f)
        self.assertEqual(rc, 2)
        self.assertEqual(f.urls, [])
        self.assertIn('LCM_DEFAULT_URL', text)

    def test_replay_on_vehicle_env_url_exits_2(self):
        os.environ['LCM_DEFAULT_URL'] = VEHICLE
        f = _LcmFactory()
        rc, text = self._main(['--replay', self.one], f)
        self.assertEqual(rc, 2)
        self.assertEqual(f.urls, [])
        self.assertIn('239.255.76.67:7667', text)

    def test_replay_lcm_url_overrides_vehicle_env(self):
        os.environ['LCM_DEFAULT_URL'] = VEHICLE
        f = _LcmFactory()
        rc, text = self._main(['--replay', self.one, '--lcm-url', ISOLATED, '--quiet'], f)
        self.assertEqual(rc, 0)
        self.assertEqual(f.urls, [ISOLATED])
        self.assertIn('bus ' + ISOLATED, text)  # start line shows the resolved URL

    def test_replay_explicit_empty_lcm_url_refused(self):
        os.environ['LCM_DEFAULT_URL'] = ISOLATED
        f = _LcmFactory()
        rc, _ = self._main(['--replay', self.one, '--lcm-url', '', '--quiet'], f)
        self.assertEqual(rc, 2)
        self.assertEqual(f.urls, [])

    def test_replay_hex_vehicle_url_refused(self):
        f = _LcmFactory()
        rc, text = self._main(['--replay', self.one, '--lcm-url',
                               'udpm://0xefff4c43:7667', '--quiet'], f)
        self.assertEqual(rc, 2)
        self.assertEqual(f.urls, [])
        self.assertIn('canonical', text)

    def test_replay_allow_vehicle_bus(self):
        f = _LcmFactory()
        rc, _ = self._main(['--replay', self.one, '--lcm-url', VEHICLE,
                            '--allow-vehicle-bus', '--quiet'], f)
        self.assertEqual(rc, 0)
        self.assertEqual(f.urls, [VEHICLE])

    def test_sine_mode_not_refused_and_uses_lcm_url(self):
        os.environ['LCM_DEFAULT_URL'] = VEHICLE
        f = _LcmFactory(stop=True)
        with self.assertRaises(_StopHere):  # reached LCM creation: no refusal
            self._main(['--quiet'], f)
        self.assertEqual(f.urls, [VEHICLE])
        f2 = _LcmFactory(stop=True)
        with self.assertRaises(_StopHere):
            self._main(['--lcm-url', ISOLATED], f2)
        self.assertEqual(f2.urls, [ISOLATED])


class TestArgs(unittest.TestCase):
    def test_sine_mode_defaults_unchanged(self):
        a = sf.parse_args([])
        self.assertIsNone(a.replay)
        self.assertEqual((a.rate, a.depth_min, a.depth_max, a.period, a.quiet),
                         (1.0, 5.0, 35.0, 60.0, False))

    def test_sine_mode_old_options_parse(self):
        a = sf.parse_args(['--rate', '2', '--depth-min', '1', '--depth-max', '9',
                           '--period', '30', '--quiet'])
        self.assertEqual((a.rate, a.depth_min, a.depth_max, a.period, a.quiet),
                         (2.0, 1.0, 9.0, 30.0, True))
        self.assertIsNone(a.replay)

    def test_replay_defaults(self):
        a = sf.parse_args(['--replay', 'x.csv'])
        self.assertEqual(a.replay, 'x.csv')
        self.assertEqual((a.speed, a.start_offset, a.duration, a.timestamps,
                          a.lcm_url, a.allow_vehicle_bus),
                         (1.0, 0.0, None, 'recorded', None, False))

    def test_timestamps_choices(self):
        with self.assertRaises(SystemExit):
            sf.parse_args(['--replay', 'x.csv', '--timestamps', 'bogus'])


if __name__ == '__main__':
    unittest.main()
