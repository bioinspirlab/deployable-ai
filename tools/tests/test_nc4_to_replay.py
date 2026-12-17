"""tools/nc4_to_replay.py: LRAUV .nc4 -> uniform-grid replay CSV for sim_frontseat --replay.

Builds a small synthetic HDF5 file shaped like a Tethys .nc4 (one root dataset per
variable, each with its own `<name>_time` axis in epoch seconds).
"""
import calendar
import contextlib
import io
import csv
import hashlib
import math
import os
import shutil
import sys
import tempfile
import unittest

import h5py
import numpy as np

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for _p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'tools')):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import nc4_to_replay as n  # noqa: E402

# 2026-11-06T01:14:00Z
T0 = float(calendar.timegm((2026, 11, 6, 1, 14, 0)))
LAT_DEG = 36.703189
LON_DEG = -122.034382


def _write_nc4(path):
    """Synthetic nc4: depth/lat/lon every 0.4 s for 10 s; rudder/elevator logged on change."""
    t = T0 + 0.4 * np.arange(26)  # T0 .. T0+10.0
    with h5py.File(path, 'w') as f:
        # depth = seconds since T0, so an interpolation would be visible
        f['depth'] = (t - T0).astype(np.float32)
        f['depth_time'] = t
        f['latitude'] = np.radians(LAT_DEG + 1e-5 * (t - T0))
        f['latitude_time'] = t
        f['longitude'] = np.radians(LON_DEG + 1e-5 * (t - T0))
        f['longitude_time'] = t
        f['platform_rudder_angle'] = np.array([0.1, 0.2, -0.1], dtype=np.float32)
        f['platform_rudder_angle_time'] = np.array([T0 + 0.0, T0 + 3.3, T0 + 7.0])
        # elevator starts 2 s late -> blank before its first sample
        f['platform_elevator_angle'] = np.array([-0.05, 0.15], dtype=np.float32)
        f['platform_elevator_angle_time'] = np.array([T0 + 2.0, T0 + 6.2])


def _read(path):
    with open(path) as f:
        lines = f.read().splitlines()
    comments = [ln for ln in lines if ln.startswith('#')]
    body = [ln for ln in lines if not ln.startswith('#')]
    rows = list(csv.DictReader(body))
    return comments, rows


def _row_at(rows, t):
    for r in rows:
        if abs(float(r['t']) - t) < 1e-4:
            return r
    raise AssertionError('no row at t={}'.format(t))


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.nc4 = os.path.join(self.tmp, 'synthetic.nc4')
        _write_nc4(self.nc4)
        self.out = os.path.join(self.tmp, 'replay.csv')

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_tool(self, *extra):
        rc = n.main([self.nc4, '-o', self.out] + list(extra))
        self.assertEqual(rc, 0)
        return _read(self.out)


class TestGridAndHold(_Base):
    def test_columns_in_order(self):
        _, rows = self.run_tool()
        self.assertEqual(list(rows[0].keys()),
                         ['t', 'depth', 'latitude', 'longitude',
                          'platform_rudder_angle', 'platform_elevator_angle'])

    def test_default_window_is_first_to_last_depth_sample_at_2hz(self):
        _, rows = self.run_tool()
        ts = [float(r['t']) for r in rows]
        self.assertAlmostEqual(ts[0], T0, places=3)
        self.assertAlmostEqual(ts[-1], T0 + 10.0, places=3)
        self.assertEqual(len(rows), 21)
        steps = np.diff(ts)
        self.assertTrue(np.allclose(steps, 0.5, atol=1e-6), steps)

    def test_rate_option_changes_grid(self):
        _, rows = self.run_tool('--rate', '1')
        self.assertEqual(len(rows), 11)

    def test_depth_is_zero_order_hold_not_interpolated(self):
        _, rows = self.run_tool()
        # grid T0+0.5 falls between samples at +0.4 (0.4 m) and +0.8 (0.8 m):
        # hold gives 0.4, linear interpolation would give 0.5
        self.assertAlmostEqual(float(_row_at(rows, T0 + 0.5)['depth']), 0.4, places=4)
        self.assertAlmostEqual(float(_row_at(rows, T0 + 1.5)['depth']), 1.2, places=4)

    def test_sample_exactly_at_grid_time_is_used(self):
        _, rows = self.run_tool()
        # T0+2.0 is both a grid time and a depth sample time (5 * 0.4)
        self.assertAlmostEqual(float(_row_at(rows, T0 + 2.0)['depth']), 2.0, places=4)
        # elevator's first sample is exactly at T0+2.0
        self.assertAlmostEqual(
            float(_row_at(rows, T0 + 2.0)['platform_elevator_angle']), -0.05, places=6)

    def test_rudder_holds_last_logged_value(self):
        _, rows = self.run_tool()
        r = lambda t: float(_row_at(rows, t)['platform_rudder_angle'])  # noqa: E731
        self.assertAlmostEqual(r(T0 + 0.0), 0.1, places=6)
        self.assertAlmostEqual(r(T0 + 3.0), 0.1, places=6)    # before the 3.3 change
        self.assertAlmostEqual(r(T0 + 3.5), 0.2, places=6)    # after it, not a blend
        self.assertAlmostEqual(r(T0 + 6.5), 0.2, places=6)
        self.assertAlmostEqual(r(T0 + 7.0), -0.1, places=6)
        self.assertAlmostEqual(r(T0 + 10.0), -0.1, places=6)  # held to the end

    def test_blank_before_first_sample(self):
        _, rows = self.run_tool()
        for t in (T0, T0 + 0.5, T0 + 1.0, T0 + 1.5):
            self.assertEqual(_row_at(rows, t)['platform_elevator_angle'], '')
        self.assertNotEqual(_row_at(rows, T0 + 2.0)['platform_elevator_angle'], '')
        # the other columns are present in those early rows
        self.assertNotEqual(_row_at(rows, T0)['depth'], '')
        self.assertNotEqual(_row_at(rows, T0)['platform_rudder_angle'], '')


class TestUnits(_Base):
    def test_lat_lon_converted_to_degrees(self):
        _, rows = self.run_tool()
        r = _row_at(rows, T0 + 2.0)
        self.assertAlmostEqual(float(r['latitude']), LAT_DEG + 2e-5, places=7)
        self.assertAlmostEqual(float(r['longitude']), LON_DEG + 2e-5, places=7)

    def test_rudder_and_elevator_stay_radians(self):
        _, rows = self.run_tool()
        r = _row_at(rows, T0 + 7.0)
        self.assertAlmostEqual(float(r['platform_rudder_angle']), -0.1, places=6)
        self.assertAlmostEqual(float(r['platform_elevator_angle']), 0.15, places=6)
        self.assertLess(abs(float(r['platform_rudder_angle'])), math.pi)

    def test_depth_stays_meters(self):
        _, rows = self.run_tool()
        self.assertAlmostEqual(float(_row_at(rows, T0 + 10.0)['depth']), 10.0, places=4)


class TestWindow(_Base):
    def test_window_by_iso(self):
        _, rows = self.run_tool('--start', '2026-11-06T01:14:02Z',
                                '--end', '2026-11-06T01:14:05Z')
        ts = [float(r['t']) for r in rows]
        self.assertAlmostEqual(ts[0], T0 + 2.0, places=3)
        self.assertAlmostEqual(ts[-1], T0 + 5.0, places=3)
        self.assertEqual(len(rows), 7)

    def test_window_by_iso_with_offset_suffix(self):
        _, rows = self.run_tool('--start', '2026-11-06T01:14:02+00:00',
                                '--duration', '1')
        ts = [float(r['t']) for r in rows]
        self.assertAlmostEqual(ts[0], T0 + 2.0, places=3)
        self.assertAlmostEqual(ts[-1], T0 + 3.0, places=3)

    def test_window_by_offset_and_duration(self):
        _, rows = self.run_tool('--start-offset', '1', '--duration', '2')
        ts = [float(r['t']) for r in rows]
        self.assertAlmostEqual(ts[0], T0 + 1.0, places=3)
        self.assertAlmostEqual(ts[-1], T0 + 3.0, places=3)
        self.assertEqual(len(rows), 5)
        # the cut keeps zero-order hold from before the window (rudder 0.1 since T0)
        self.assertAlmostEqual(float(rows[0]['platform_rudder_angle']), 0.1, places=6)

    def test_start_and_start_offset_are_exclusive(self):
        with self.assertRaises(SystemExit):
            n.main([self.nc4, '-o', self.out, '--start', '2026-11-06T01:14:02Z',
                    '--start-offset', '1'])

    def test_empty_window_is_an_error(self):
        with self.assertRaises(SystemExit) as cm:
            n.main([self.nc4, '-o', self.out, '--start', '2026-11-06T01:14:05Z',
                    '--end', '2026-11-06T01:14:02Z'])
        self.assertEqual(cm.exception.code, 2)

    def _no_csv_exit_2(self, *extra):
        with self.assertRaises(SystemExit) as cm:
            n.main([self.nc4, '-o', self.out] + list(extra))
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse(os.path.exists(self.out))

    def test_window_wholly_before_depth_is_an_error(self):
        self._no_csv_exit_2('--start', '2026-11-06T01:13:00Z', '--end', '2026-11-06T01:13:59Z')

    def test_window_wholly_after_depth_is_an_error(self):
        self._no_csv_exit_2('--start', '2026-11-06T01:14:11Z', '--duration', '30')

    def test_window_after_depth_by_offset_is_an_error(self):
        self._no_csv_exit_2('--start-offset', '10.5')

    def test_partial_overlap_warns_and_writes(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = n.main([self.nc4, '-o', self.out, '--start', '2026-11-06T01:13:58Z',
                         '--end', '2026-11-06T01:14:01Z'])
        self.assertEqual(rc, 0)
        self.assertIn('warning', err.getvalue())
        _, rows = _read(self.out)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]['depth'], '')          # before the first sample
        self.assertNotEqual(rows[-1]['depth'], '')

    def test_duration_zero_is_one_row_snapshot(self):
        _, rows = self.run_tool('--start-offset', '2', '--duration', '0')
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]['t']), T0 + 2.0, places=3)

    def test_non_finite_window_option_refused(self):
        for opt in (['--start-offset', 'nan'], ['--duration', 'inf'], ['--rate', 'nan']):
            with self.assertRaises(SystemExit) as cm:
                n.main([self.nc4, '-o', self.out] + opt)
            self.assertEqual(cm.exception.code, 2, opt)


class TestNonFinite(_Base):
    def setUp(self):
        super(TestNonFinite, self).setUp()
        # depth: a NaN time, an inf time, an inf value and a NaN value
        with h5py.File(self.nc4, 'a') as f:
            t = f['depth_time'][:]
            v = f['depth'][:].astype(np.float64)
            t[3] = np.nan          # sample at +1.2 loses its time
            t[7] = np.inf          # sample at +2.8 loses its time
            v[5] = np.inf          # sample at +2.0
            v[10] = np.nan         # sample at +4.0
            del f['depth_time'], f['depth']
            f['depth_time'] = t
            f['depth'] = v

    def test_non_finite_times_dropped_with_a_note(self):
        series = None
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            series = n.load_series(self.nc4)
        t, v = series['depth']
        self.assertEqual(t.size, 24)
        self.assertTrue(np.all(np.isfinite(t)))
        self.assertIn('depth', err.getvalue())
        self.assertIn('2 non-finite', err.getvalue())

    def test_dropped_time_sample_is_not_held(self):
        with contextlib.redirect_stderr(io.StringIO()):
            _, rows = self.run_tool()
        # +1.2 lost its time: at +1.5 the hold is the +0.8 sample, not 1.2
        self.assertAlmostEqual(float(_row_at(rows, T0 + 1.5)['depth']), 0.8, places=4)
        self.assertNotIn('nan', open(self.out).read().lower())

    def test_non_finite_values_written_blank(self):
        with contextlib.redirect_stderr(io.StringIO()):
            _, rows = self.run_tool()
        self.assertEqual(_row_at(rows, T0 + 2.0)['depth'], '')   # inf value held
        self.assertEqual(_row_at(rows, T0 + 4.0)['depth'], '')   # nan value held
        self.assertAlmostEqual(float(_row_at(rows, T0 + 2.5)['depth']), 2.4, places=4)
        text = open(self.out).read().lower()
        self.assertNotIn('inf', text)
        self.assertNotIn('nan', text)


class TestHeader(_Base):
    def test_comment_lines_carry_source_sha_window_units(self):
        comments, _ = self.run_tool('--start-offset', '1', '--duration', '2')
        text = '\n'.join(comments)
        with open(self.nc4, 'rb') as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        self.assertIn('synthetic.nc4', text)
        self.assertIn(sha, text)
        self.assertIn('2026-11-06T01:14:01', text)
        self.assertIn('2026-11-06T01:14:03', text)
        for col, unit in (('depth', 'meter'), ('latitude', 'degree'),
                          ('longitude', 'degree'), ('platform_rudder_angle', 'radian'),
                          ('platform_elevator_angle', 'radian')):
            self.assertIn('{}={}'.format(col, unit), text)

    def test_comments_precede_header(self):
        self.run_tool()
        with open(self.out) as f:
            lines = f.read().splitlines()
        first_data = next(i for i, ln in enumerate(lines) if not ln.startswith('#'))
        self.assertGreater(first_data, 0)
        self.assertTrue(lines[first_data].startswith('t,'))
        self.assertTrue(all(not ln.startswith('#') for ln in lines[first_data:]))


class TestRoundTripIntoSimFrontseat(_Base):
    def test_sim_frontseat_reads_the_csv(self):
        import sim_frontseat as sf
        self.run_tool()
        rows = sf.read_replay_csv(self.out)
        self.assertEqual(len(rows), 21)
        t, values = rows[0]
        names = [v[0] for v in values]
        # elevator blank in the first row -> not published
        self.assertEqual(names, ['depth', 'latitude', 'longitude', 'platform_rudder_angle'])
        self.assertAlmostEqual(t, T0, places=3)


if __name__ == '__main__':
    unittest.main()
