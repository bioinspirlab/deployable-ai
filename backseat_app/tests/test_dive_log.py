"""Per-dive CSV log (backseat_app/dive_log.py) and its BackseatProcessor hooks.

No LCM sockets: processors get a None lcm instance and their publishers are
replaced before any tick. conftest.py points dive_log.REPO_ROOT at a temp dir,
so a cfg with dir: '' (the real app_cfg.yaml) never writes into the repo.
"""
import csv
import errno
import json
import logging
import math
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import yaml

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

from mwt import class_count_t, detection_list_t, per_class_count_t  # noqa: E402

from backseat_app import dive_log  # noqa: E402
from backseat_app.dive_log import DiveCsvLog  # noqa: E402
from backseat_app.processing import BackseatProcessor  # noqa: E402
from lrauv.LCM.Publisher import LcmPublisher  # noqa: E402

# Spelled out (not imported) so a change to dive_log.COLUMNS fails here:
# tools/plot_dive_csv.py depends on this order.
COLS_LINE = ('row_type,utc,t,fs_t,depth,lat,lon,state,target_count,counts,smoothed_signal,published,go_down,'
             'speed_cmd,rudder_cmd,rudder_preset,in_leg,leg_depth,circle_min,circle_max,band_min,band_max,'
             'rudder_angle,elevator_angle,class,conf,frame_utime,det_seq,x0,y0,x1,y1,event')
COLS = COLS_LINE.split(',')
UNITS = ('t,fs_t: epoch s; depth,leg_depth,circle_*,band_*: m; lat,lon: deg; '
         'rudder_cmd,rudder_preset: deg; rudder_preset: the rudder that the next leg starts '
         'with, sent as _.RudderCommand while in_leg is 0 (rudder_cmd is then blank); '
         "rudder_angle,elevator_angle: deg (converted from the slate unit; raw if the unit "
         "is unknown; see 'unit' events); conf: 0-1; "
         'frame_utime: us; x0..y1: 0-1 normalised; '
         'published: 1 = commands sent to the frontseat this tick; '
         'counts (tick rows): detections of every class since the previous tick, '
         "non-zero only, sorted by name, 'name:count|name:count' (':' and '|' in a name "
         "become '_'); blank = none")
REAL_CFG = os.path.join(_repo, 'backseat_app', 'config', 'app_cfg.yaml')
PLOT = os.path.join(_repo, 'tools', 'plot_dive_csv.py')
TARGET = 'Apolemia'
EPOCH = 1.7e9


class Clock:
    """Fake clock. time.monotonic() -> t, time.time() -> EPOCH + t."""

    def __init__(self, t=1000.0):
        self.t = float(t)

    def wall(self):
        return EPOCH + self.t

    def mono(self):
        return self.t


def patch_time(test, clock):
    # Same approach as test_hockey_stop_stop_pattern: patch the time module itself.
    for name, fake in (('time.time', clock.wall), ('time.monotonic', clock.mono)):
        p = mock.patch(name, fake)
        p.start()
        test.addCleanup(p.stop)


def _path(x):
    """A DiveCsvLog -> its path once the writer thread has drained; a path -> itself."""
    if isinstance(x, DiveCsvLog):
        assert x.drain(5.0), 'dive log writer did not drain'
        return x.path
    return x


def read_log(x):
    """-> (meta dict, column-header line, list of row dicts). x: path or DiveCsvLog."""
    with open(_path(x), newline='') as f:
        lines = f.read().splitlines()
    meta = {}
    i = 0
    while i < len(lines) and lines[i].startswith('#'):
        key, _, val = lines[i][2:].partition(': ')
        meta[key] = val
        i += 1
    header = lines[i] if i < len(lines) else None
    rows = list(csv.DictReader(lines[i:])) if header else []
    return meta, header, rows


def slurp(x):
    with open(_path(x)) as f:
        return f.read()


def by_type(rows, row_type):
    return [r for r in rows if r['row_type'] == row_type]


class _RecordingPublisher:
    def __init__(self):
        self.vars = {}
        self.slates = []

    def clear_msg(self):
        self.vars = {}

    def add_variable(self, name, value, unit):
        self.vars[name] = value

    def timestamp(self, *a):
        pass

    def publish(self, *a):
        self.slates.append(dict(self.vars))


class _FakeSyslog:
    def __init__(self):
        self.msgs = []

    def publish_syslog(self, priority='INFO', msg=''):
        self.msgs.append((priority, msg))


class _FakeLcm:
    def __init__(self):
        self.sent = []

    def publish(self, channel, data):
        self.sent.append((channel, data))


class FakeFile:
    """Wraps the real CSV file object. Records which threads write/flush/close;
    write() can wait on `gate` (5 s cap, then RuntimeError) and write/flush can
    raise ENOSPC from the Nth call on."""

    def __init__(self, f, gate=None, fail_write_at=None, fail_flush_at=None):
        self.f = f
        self.gate = gate
        self.fail_write_at = fail_write_at
        self.fail_flush_at = fail_flush_at
        self.entered = threading.Event()
        self.threads = set()
        self.writes = 0
        self.flushes = 0

    def write(self, text):
        self.threads.add(threading.get_ident())
        self.entered.set()
        if self.gate is not None and not self.gate.wait(5.0):
            raise RuntimeError('FakeFile gate never opened')
        self.writes += 1
        if self.fail_write_at is not None and self.writes >= self.fail_write_at:
            raise OSError(errno.ENOSPC, 'No space left on device')
        return self.f.write(text)

    def flush(self):
        self.threads.add(threading.get_ident())
        self.flushes += 1
        if self.fail_flush_at is not None and self.flushes >= self.fail_flush_at:
            raise OSError(errno.ENOSPC, 'No space left on device')
        self.f.flush()

    def close(self):
        self.threads.add(threading.get_ident())
        self.f.close()


def patch_open(test, **kw):
    """dive_log opens its CSV through FakeFile(**kw); returns the list of fakes."""
    fakes = []
    real = dive_log._open_csv

    def opener(path):
        fake = FakeFile(real(path), **kw)
        fakes.append(fake)
        return fake
    p = mock.patch.object(dive_log, '_open_csv', opener)
    p.start()
    test.addCleanup(p.stop)
    return fakes


DIVE_LOGGERS = ('backseat_app.dive_log', 'backseat_app.processing')


class CaptureLogs(logging.Handler):
    """Context manager: records WARNING+ from the dive_log and processing loggers.
    With `gate`, emit() blocks until the gate opens (5 s cap), like a stream or
    file handler on a stalled filesystem."""

    def __init__(self, gate=None):
        super().__init__(level=logging.WARNING)
        self.gate = gate
        self.records = []

    def emit(self, record):
        self.records.append(record)
        if self.gate is not None:
            self.gate.wait(5.0)

    def __enter__(self):
        for name in DIVE_LOGGERS:
            lg = logging.getLogger(name)
            lg.addHandler(self)
            lg.setLevel(logging.WARNING)
        return self

    def __exit__(self, *exc):
        for name in DIVE_LOGGERS:
            lg = logging.getLogger(name)
            lg.removeHandler(self)
            lg.setLevel(logging.NOTSET)
        if self.gate is not None:
            self.gate.set()


def det_msg(dets, utime=123456789, seq=7):
    """dets: list of (class, conf, (x0, y0, x1, y1))."""
    m = detection_list_t()
    m.utime = utime
    m.seq = seq
    m.inference_hz = 2.0
    m.n = len(dets)
    m.class_name = [d[0] for d in dets]
    m.conf = [d[1] for d in dets]
    m.x0 = [d[2][0] for d in dets]
    m.y0 = [d[2][1] for d in dets]
    m.x1 = [d[2][2] for d in dets]
    m.y1 = [d[2][3] for d in dets]
    return m.encode()


# ======================================================================
# DiveCsvLog unit tests
# ======================================================================
class TestDiveCsvLogUnit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.clock = Clock()

    def make(self, sub='logs', link=None, **kw):
        d = DiveCsvLog(os.path.join(self.tmp, sub), link=link, clock=self.clock.wall, **kw)
        self.addCleanup(d.close)
        return d

    def test_header_before_rows_even_when_rows_arrive_first(self):
        d = self.make()
        d.row('tick', depth=12.345, state='YOYO_DESCENDING')
        d.row('event', event='first')
        self.assertEqual(slurp(d), '')        # rows are held until the header
        d.write_header({'strategy': 'hockey_stop'})
        d.row('event', event='after')
        meta, header, rows = read_log(d)
        self.assertTrue(slurp(d).startswith('# schema: 3\n'))
        self.assertEqual(meta['strategy'], 'hockey_stop')
        self.assertEqual(header, COLS_LINE)
        self.assertEqual([r['row_type'] for r in rows], ['tick', 'event', 'event'])
        self.assertEqual([r['event'] for r in rows], ['', 'first', 'after'])
        self.assertEqual(rows[0]['depth'], '12.35')

    def test_header_written_once(self):
        d = self.make()
        d.write_header({'strategy': 'a'})
        d.write_header({'strategy': 'b'})
        text = slurp(d)
        self.assertEqual(text.count('# schema: 3'), 1)
        self.assertEqual(text.splitlines().count(COLS_LINE), 1)
        self.assertNotIn('strategy: b', text)

    def test_exact_column_header_columns_units(self):
        d = self.make()
        d.write_header({})
        meta, header, _ = read_log(d)
        self.assertEqual(header, COLS_LINE)
        self.assertEqual(meta['columns'], COLS_LINE)
        self.assertEqual(meta['units'], UNITS)
        self.assertEqual(list(dive_log.COLUMNS), COLS)

    def test_row_formats(self):
        d = self.make()
        d.write_header({})
        self.clock.t = 1234.5678
        d.row('det', fs_t=EPOCH + 1.23456, depth=55.555, lat=36.123456789, lon=-122.987654321,
              conf=0.87654, x0=0.123456, y0=0.5, x1=1.0, y1=0.98765, frame_utime=1700000001234567,
              det_seq=42, go_down=True, in_leg=False, smoothed_signal=0.1234567, target_count=3,
              **{'class': 'Praya dubia'})
        r = read_log(d)[2][0]
        self.assertEqual(r['t'], '%.3f' % (EPOCH + 1234.5678))
        self.assertEqual(r['utc'], '2023-11-14T22:33:54.568Z')
        self.assertEqual(r['fs_t'], '%.3f' % (EPOCH + 1.23456))
        self.assertEqual(r['depth'], '%.2f' % 55.555)
        self.assertEqual(r['lat'], '36.1234568')
        self.assertEqual(r['lon'], '-122.9876543')
        self.assertEqual(r['conf'], '0.877')
        self.assertEqual((r['x0'], r['y0'], r['x1'], r['y1']), ('0.1235', '0.5000', '1.0000', '0.9877'))
        self.assertEqual(r['frame_utime'], '1700000001234567')
        self.assertEqual(r['det_seq'], '42')
        self.assertEqual((r['go_down'], r['in_leg']), ('1', '0'))
        self.assertEqual(r['smoothed_signal'], '0.123457')
        self.assertEqual(r['target_count'], '3')
        self.assertEqual(r['class'], 'Praya dubia')
        self.assertEqual(r['event'], '')
        self.assertEqual(r['speed_cmd'], '')

    def test_unknown_column_raises(self):
        d = self.make()
        with self.assertRaises(ValueError):
            d.row('tick', not_a_column=1)

    def test_open_x_collision_suffix(self):
        d1 = self.make()
        with open(d1.path, 'a') as f:
            f.write('# keep me\n')
        d2 = self.make()
        d3 = self.make()
        base = d1.path[:-len('.csv')]
        self.assertTrue(os.path.basename(d1.path).startswith('dive_20231114T'))
        self.assertTrue(d1.path.endswith('Z.csv'))
        self.assertEqual(d2.path, base + '_1.csv')
        self.assertEqual(d3.path, base + '_2.csv')
        with open(d1.path) as f:
            self.assertEqual(f.read(), '# keep me\n')   # never clobbered

    def test_filename_is_utc_of_wall_clock(self):
        self.clock.t = 0.0   # EPOCH = 1.7e9 = 2023-11-14T22:13:20Z
        d = self.make()
        self.assertEqual(os.path.basename(d.path), 'dive_20231114T221320Z.csv')
        d.write_header({})
        self.assertEqual(read_log(d)[0]['start_utc'], '2023-11-14T22:13:20Z')

    def test_link_relative_and_repointed(self):
        link = os.path.join(self.tmp, 'dive.csv')
        d1 = self.make(link=link)
        self.assertTrue(os.path.islink(link))
        target = os.readlink(link)
        self.assertFalse(os.path.isabs(target))
        self.assertEqual(target, os.path.join('logs', os.path.basename(d1.path)))
        self.clock.t += 5.0
        d2 = self.make(link=link)
        self.assertNotEqual(d1.path, d2.path)
        self.assertEqual(os.readlink(link), os.path.join('logs', os.path.basename(d2.path)))
        d2.write_header({'strategy': 'second'})
        d2.drain(5.0)
        with open(link) as f:
            self.assertIn('# strategy: second', f.read())
        # no temp link left behind
        self.assertEqual(sorted(os.listdir(self.tmp)), ['dive.csv', 'logs'])

    def test_link_that_is_a_regular_file_is_left_alone(self):
        link = os.path.join(self.tmp, 'dive.csv')
        with open(link, 'w') as f:
            f.write('precious')
        with self.assertLogs('backseat_app.dive_log', level='WARNING'):
            d = self.make(link=link)
        self.assertFalse(os.path.islink(link))
        with open(link) as f:
            self.assertEqual(f.read(), 'precious')
        d.write_header({})
        d.row('event', event='still written')
        self.assertEqual(read_log(d)[2][0]['event'], 'still written')

    def test_link_that_is_a_directory_is_left_alone(self):
        link = os.path.join(self.tmp, 'dive.csv')
        os.makedirs(os.path.join(link, 'inner'))
        with self.assertLogs('backseat_app.dive_log', level='WARNING'):
            d = self.make(link=link)
        self.assertTrue(os.path.isdir(link) and not os.path.islink(link))
        self.assertEqual(os.listdir(link), ['inner'])
        d.write_header({})
        d.row('event', event='still written')
        self.assertEqual(read_log(d)[2][0]['event'], 'still written')

    def test_hash_and_newline_sanitised(self):
        d = self.make()
        d.row('event', event='trigger #3\nsecond line\r', state='A#B')
        d.write_header({'strategy': 'x#y\nz', 'strategy_cfg': '{"a": "#"}'})
        text = slurp(d)
        lines = text.splitlines()
        self.assertEqual(sum(1 for ln in lines if '#' in ln),
                         sum(1 for ln in lines if ln.startswith('# ')))
        for ln in lines:
            if ln.startswith('#'):
                self.assertEqual(ln.count('#'), 1)
        meta, _, rows = read_log(d)
        self.assertEqual(len(rows), 1)
        self.assertNotIn('#', rows[0]['event'])
        self.assertNotIn('\n', rows[0]['event'])
        self.assertIn('trigger', rows[0]['event'])
        self.assertIn('second line', rows[0]['event'])
        self.assertNotIn('#', rows[0]['state'])
        self.assertNotIn('#', meta['strategy'])
        self.assertIn('z', meta['strategy'])        # newline folded, not cut
        self.assertEqual(len([k for k in meta if k == 'strategy']), 1)

    def test_unwritable_dir_no_exception(self):
        blocker = os.path.join(self.tmp, 'a_file')
        with open(blocker, 'w') as f:
            f.write('x')
        with self.assertLogs('backseat_app.dive_log', level='ERROR'):
            d = DiveCsvLog(os.path.join(blocker, 'sub'), link=os.path.join(self.tmp, 'dive.csv'),
                           clock=self.clock.wall)
        self.assertIsNone(d.path)
        d.row('tick', depth=1.0)
        d.write_header({'strategy': 'x'})
        self.assertFalse(d.header_overdue())
        d.close()
        d.close()
        self.assertFalse(os.path.lexists(os.path.join(self.tmp, 'dive.csv')))

    def test_readonly_dir_no_exception(self):
        if os.geteuid() == 0:
            self.skipTest('root ignores directory permissions')
        ro = os.path.join(self.tmp, 'ro')
        os.makedirs(ro)
        os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, ro, stat.S_IRWXU)
        with self.assertLogs('backseat_app.dive_log', level='ERROR'):
            d = DiveCsvLog(ro, clock=self.clock.wall)
        self.assertIsNone(d.path)
        d.row('tick', depth=1.0)
        d.write_header({})
        d.close()

    def test_prebuffer_cap_drops_oldest_and_reports(self):
        d = self.make(prebuffer_max=5)
        for i in range(8):
            d.row('event', event='e%d' % i)
        self.assertEqual(d.dropped, 3)
        d.write_header({'strategy': 's'})
        meta, _, rows = read_log(d)
        self.assertEqual([r['event'] for r in rows], ['e3', 'e4', 'e5', 'e6', 'e7'])
        self.assertEqual(meta['dropped_prebuffer_rows'], '3')

    def test_no_dropped_key_when_nothing_dropped(self):
        d = self.make(prebuffer_max=5)
        d.row('event', event='e')
        d.write_header({})
        self.assertNotIn('dropped_prebuffer_rows', read_log(d)[0])

    def test_default_prebuffer_cap(self):
        self.assertEqual(dive_log.PREBUFFER_MAX, 5000)
        d = self.make()
        for i in range(5003):
            d.row('event', event='e%d' % i)
        self.assertEqual(d.dropped, 3)

    def test_header_overdue_after_60s(self):
        d = self.make()
        self.clock.t += 59.9
        self.assertFalse(d.header_overdue())
        self.clock.t += 0.1
        self.assertTrue(d.header_overdue())
        d.write_header({})
        self.assertFalse(d.header_overdue())

    def test_rows_on_disk_after_drain(self):
        d = self.make()
        d.write_header({})
        d.row('event', event='now')
        self.assertTrue(d.drain(5.0))
        with open(d.path) as f:          # second handle: the writer flushed the batch
            self.assertIn('now', f.read())

    def test_close_idempotent_and_rows_after_close_ignored(self):
        d = self.make()
        d.write_header({})
        d.close()
        d.close()
        d.row('event', event='late')
        self.assertEqual(read_log(d)[2], [])


class TestHelpers(unittest.TestCase):
    def test_resolve_paths_defaults_to_repo_root(self):
        # conftest points REPO_ROOT at a temp dir
        root = dive_log.REPO_ROOT
        self.assertNotEqual(os.path.abspath(root), _repo)
        self.assertEqual(dive_log.resolve_paths({'dir': '', 'link': ''}),
                         (os.path.join(root, 'dive_logs'), os.path.join(root, 'dive.csv')))
        self.assertEqual(dive_log.resolve_paths({'dir': '/x/y', 'link': '/x/d.csv'}),
                         ('/x/y', '/x/d.csv'))

    def test_real_cfg_requests_rudder_and_elevator(self):
        with open(REAL_CFG) as f:
            cfg = yaml.safe_load(f)
        self.assertEqual(dive_log.slate_request_names(cfg),
                         ['depth', 'latitude', 'longitude',
                          'platform_elevator_angle', 'platform_rudder_angle'])
        self.assertEqual(cfg['lrauv_data'], ['depth', 'latitude', 'longitude'])   # not mutated

    def test_extra_vars_empty_request_list_unchanged(self):
        cfg = {'lrauv_data': ['depth', 'latitude', 'longitude'],
               'dive_log': {'enabled': True, 'extra_vars': {}}}
        self.assertEqual(dive_log.slate_request_names(cfg), ['depth', 'latitude', 'longitude'])

    def test_extra_vars_added_to_request(self):
        cfg = {'lrauv_data': ['depth', 'latitude', 'longitude'],
               'dive_log': {'enabled': True,
                            'extra_vars': {'rudder_angle': 'X.rudder', 'elevator_angle': 'X.elev'}}}
        self.assertEqual(dive_log.slate_request_names(cfg),
                         ['depth', 'latitude', 'longitude', 'X.elev', 'X.rudder'])
        self.assertEqual(cfg['lrauv_data'], ['depth', 'latitude', 'longitude'])  # not mutated

    def test_extra_vars_ignored_when_disabled_or_absent(self):
        for block in (None, {'enabled': False, 'extra_vars': {'rudder_angle': 'X.rudder'}}):
            cfg = {'lrauv_data': ['depth']}
            if block is not None:
                cfg['dive_log'] = block
            self.assertEqual(dive_log.slate_request_names(cfg), ['depth'])

    def test_extra_var_unknown_column_ignored(self):
        cfg = {'dive_log': {'enabled': True, 'extra_vars': {'not_a_col': 'X.a', 'rudder_angle': 'X.r'}}}
        with self.assertLogs('backseat_app.dive_log', level='WARNING'):
            self.assertEqual(dive_log.extra_var_columns(cfg), {'X.r': 'rudder_angle'})

    def test_both_cfgs_have_the_block(self):
        for name in ('app_cfg.yaml', 'app_cfg.yaml.ops'):
            with open(os.path.join(_repo, 'backseat_app', 'config', name)) as f:
                cfg = yaml.safe_load(f)
            self.assertEqual(cfg['dive_log'], {
                'enabled': True, 'dir': '', 'link': '',
                'extra_vars': {'rudder_angle': 'platform_rudder_angle',
                               'elevator_angle': 'platform_elevator_angle'}}, name)
            self.assertEqual(cfg.get('lcm_detection_list_channel'), 'DETECTION_LIST')


# ======================================================================
# Processor path
# ======================================================================
def hockey_cfg(tmp, pattern='stop', **dive):
    block = {
        'min_depth_limit': 20.0, 'max_depth_limit': 100.0, 'pitch_angle': 15.0,
        'hockey_stop_duration_sec': 15.0, 'hockey_stop_speed': -1.0,
        'hockey_stop_rudder': 30.0, 'leg_rudder_angle': 12.0, 'leg_speed': 1.0,
        'leg_timeout_no_detection_sec': 30.0, 'detection_threshold': 1,
        'detection_max_gap_sec': 30.0, 'post_detection_pattern': pattern,
        'max_leg_minutes': 0.0, 'transit_speed': 0.8, 'stop_brake_sec': 10.0,
        'stop_hold_sec': 10.0, 'rearm_holdoff_sec': 60.0, 'arm_delay_sec': 5.0,
    }
    dl = {'enabled': True, 'dir': os.path.join(tmp, 'dive_logs'),
          'link': os.path.join(tmp, 'dive.csv'), 'extra_vars': {}}
    dl.update(dive)
    return {
        'lcm_data_pub_channel': 'unused_test_channel',
        'lrauv_data': ['depth', 'latitude', 'longitude'],
        'telemetry_dir': tmp,
        'active_strategy': 'hockey_stop',
        'state_syslog_interval_s': 0,
        'target_priorities': [TARGET],
        'detection': {'conf': 0.4, 'weights': 'weights/test.pt'},
        'deployment': {'prefix': 'TritonTest'},
        'hockey_stop': block,
        'dive_log': dl,
    }


# _.bs_target_species = 1 | 2 (Batho filters + Praya dubia), decoded in bit order.
BATHO_PRAYA = ['Bathochordaeus inner filter', 'Bathochordaeus outer filter', 'Praya dubia']

# Every knob tritoncam_hockey_stop.tl publishes, so one call latches at once
# (a missing optional knob waits MISSION_CFG_OPTIONAL_GRACE_SEC).
# leg_rudder_angle = the hockey_cfg value; target_species 0 = keep the YAML list.
KNOBS_HOCKEY = {
    'bs_strategy': 2, 'bs_detection_threshold': 1, 'bs_detection_max_gap_sec': 30,
    'bs_post_detection_pattern': 3, 'bs_leg_timeout_no_detection_sec': 30,
    'bs_spiral_growth_minutes': 5, 'bs_max_leg_minutes': 0,
    'bs_min_depth_limit': 20, 'bs_max_depth_limit': 100,
    'bs_leg_rudder_angle': 12, 'bs_target_species': 0,
}


class _ProcTest(unittest.TestCase):
    def assertG6(self, text, value):
        """CSV '%.6g' text equals value to 6 significant digits."""
        self.assertNotEqual(text, '')
        self.assertTrue(math.isclose(float(text), value, rel_tol=1e-5, abs_tol=1e-9),
                        '%s != %r' % (text, value))

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.clock = Clock(5000.0)
        patch_time(self, self.clock)
        self.fs_times = []

    def proc(self, cfg):
        p = BackseatProcessor(None, cfg)
        p.syslog = _FakeSyslog()
        p.publisher = _RecordingPublisher()
        self.addCleanup(p.close_dive_log)
        return p

    def tick(self, p, depth, count=0, cls=TARGET):
        """Advance 1 s, accumulate `count` detections, run one strategy tick."""
        self.clock.t += 1.0
        if count:
            p._accum_counts = {cls: count}
        fs_t = self.clock.wall() - 0.25        # frontseat time, a little behind the Orin
        self.fs_times.append(fs_t)
        cmds = p.handle_vehicle_state(depth, now=fs_t)
        slate = dict(p.publisher.slates[-1]) if p.publisher.slates else {}
        return cmds, slate


class TestHockeyStopProcessor(_ProcTest):
    def run_dive(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.lat, p.lon = 36.8, -121.9
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        self.assertTrue(p._mission_cfg_latched)          # guard: latched
        self.assertEqual(p.strategy.post_detection_pattern, 'stop')
        out = []
        for _ in range(5):
            out.append(self.tick(p, 50.0))
        out.append(self.tick(p, 55.0, count=1))
        for _ in range(22):
            out.append(self.tick(p, 55.5))
        return p, out

    def test_mission_targets_sent_to_detector(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p._lc = _FakeLcm()
        self.tick(p, 30.0)
        self.assertEqual(p._lc.sent, [])                   # YAML targets: nothing sent
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=1 | 2))
        self.tick(p, 31.0)
        self.tick(p, 32.0)
        self.assertEqual(len(p._lc.sent), 2)               # repeated every publish
        channel, data = p._lc.sent[-1]
        self.assertEqual(channel, 'TARGET_CLASSES')
        names = [c.class_name for c in per_class_count_t.decode(data).class_counts]
        self.assertEqual(names, BATHO_PRAYA)

    def test_mask_latch_sends_important_syslog(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=1 | 2))
        self.assertTrue(p._mission_cfg_latched)            # guard: latched
        sent = [m for m in p.syslog.msgs if 'mask' in m[1]]
        self.assertEqual(len(sent), 1, p.syslog.msgs)
        priority, msg = sent[0]
        self.assertEqual(priority, 'IMPORTANT')
        for name in BATHO_PRAYA:
            self.assertIn(name, msg)
        self.assertIn('mask 3', msg)

    def test_mask_zero_sends_no_target_syslog(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=0))
        self.assertTrue(p._mission_cfg_latched)            # guard: latched
        self.assertEqual([m for m in p.syslog.msgs if 'mask' in m[1]], [])

    def test_mask_zero_sends_nothing(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p._lc = _FakeLcm()
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=0))
        self.assertTrue(p._mission_cfg_latched)            # guard: latched
        self.tick(p, 30.0)
        self.tick(p, 31.0)
        self.assertEqual(p._lc.sent, [])                   # detector keeps the YAML list

    def test_tick_rows_match_published_commands(self):
        p, out = self.run_dive()
        meta, _, rows = read_log(p._dive)
        ticks = by_type(rows, 'tick')
        self.assertEqual(len(ticks), len(out))
        states = [c['state'] for c, _ in out]
        self.assertIn('HOCKEY_STOP', states)              # guard: the trigger fired
        self.assertIn('STOP_HOLD', states)
        self.assertEqual(states[-1], 'TRANSECT')          # resumed
        self.assertEqual(len(self.fs_times), len(ticks))
        for row, (cmds, slate), fs_t in zip(ticks, out, self.fs_times):
            self.assertEqual(row['state'], cmds['state'])
            self.assertEqual(row['published'], '1')         # 1 Hz publish, 1 s ticks
            self.assertEqual(row['fs_t'], '%.3f' % fs_t)
            self.assertNotEqual(row['fs_t'], row['t'])
            self.assertEqual(row['lat'], '36.8000000')
            self.assertEqual(row['lon'], '-121.9000000')
            # hockey_stop sends no _.GoDown: the CSV cell is blank
            self.assertEqual(row['go_down'], '')
            self.assertNotIn('_.GoDown', slate)
            self.assertG6(row['speed_cmd'], slate['_.speed_command'])
            # in_leg 0: the slate rudder is the pre-set; in_leg 1: the commanded rudder
            if slate['_.InLeg'] == 0:
                self.assertEqual(row['rudder_cmd'], '')
                self.assertG6(row['rudder_preset'], slate['_.RudderCommand'])
            else:
                self.assertG6(row['rudder_cmd'], slate['_.RudderCommand'])
                self.assertEqual(row['rudder_preset'], '')
            self.assertEqual(int(row['in_leg']), slate['_.InLeg'])
            self.assertG6(row['leg_depth'], slate['_.LegDepth'])
            self.assertEqual(row['circle_min'], '')      # hockey_stop sends no sub-band
            self.assertNotIn('_.CircleMinDepth', slate)
            self.assertG6(row['smoothed_signal'], cmds['smoothed_signal'])
            self.assertEqual((row['band_min'], row['band_max']), ('20', '100'))
            self.assertEqual((row['rudder_angle'], row['elevator_angle']), ('', ''))
            self.assertEqual(row['class'], '')
        depths = [float(r['depth']) for r in ticks]
        self.assertEqual(depths[:6], [50.0] * 5 + [55.0])
        counts = [int(r['target_count']) for r in ticks]
        self.assertEqual(counts[5], 1)
        self.assertEqual(sum(counts), 1)
        hs = [r for r in ticks if r['state'] == 'STOP_HOLD']
        self.assertTrue(hs)
        for r in hs:
            self.assertEqual((r['speed_cmd'], r['rudder_cmd'], r['in_leg']), ('0', '0', '1'))

    def test_state_change_and_trigger_events(self):
        p, out = self.run_dive()
        _, _, rows = read_log(p._dive)
        events = [r['event'] for r in by_type(rows, 'event')]
        self.assertIn('TRANSECT -> HOCKEY_STOP', events)
        self.assertIn('HOCKEY_STOP -> STOP_HOLD', events)
        self.assertIn('STOP_HOLD -> TRANSECT', events)
        self.assertFalse([e for e in events if 'YOYO' in e], events)
        trig = [e for e in events if e.startswith('trigger')]
        self.assertEqual(len(trig), 1, events)
        self.assertIn('55.0', trig[0])
        # the strategy put the trigger text in cmds['event'] on that tick
        trig_tick = [c for c, _ in out if c['state'] == 'HOCKEY_STOP'][0]
        self.assertTrue(trig_tick['event'].startswith('trigger'))
        # event rows carry the latest vehicle state
        ev = [r for r in by_type(rows, 'event') if r['event'] == 'TRANSECT -> HOCKEY_STOP'][0]
        self.assertEqual((ev['depth'], ev['state'], ev['lat']), ('55.00', 'HOCKEY_STOP', '36.8000000'))
        # no INIT pseudo-transition
        self.assertFalse([e for e in events if 'INIT' in e or e.startswith('None')])

    def test_event_key_never_published(self):
        p, out = self.run_dive()
        with_event = [c for c, _ in out if c.get('event')]
        self.assertGreaterEqual(len(with_event), 2)       # guard: trigger + stop phases
        self.assertEqual(len(p.publisher.slates), len(out))  # guard: one slate per tick
        # hockey_stop: no _.GoDown (the mission does not read it)
        allowed = {'_.speed_command', '_.RudderCommand', '_.InLeg', '_.LegDepth',
                   '_.CircleMinDepth', '_.CircleMaxDepth', '_.InYoyoCircle'}
        for slate in p.publisher.slates:
            self.assertLessEqual(set(slate), allowed)
            for v in slate.values():
                self.assertNotIsInstance(v, str)

    # --- circle pattern: full dive (search, stop, leg, resume) --------------
    def run_circle_dive(self):
        """Latch pattern 1 (circle). 5 quiet ticks, trigger at T, brake T..T+14,
        LEG T+15..T+44, exit to TRANSECT at T+45, then 6 more transect ticks."""
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_post_detection_pattern=1))
        self.assertTrue(p._mission_cfg_latched)          # guard: latched
        self.assertEqual(p.strategy.post_detection_pattern, 'circle')
        out = [self.tick(p, 50.0) for _ in range(5)]
        out.append(self.tick(p, 55.0, count=1))
        out += [self.tick(p, 55.0) for _ in range(51)]
        states = [c['state'] for c, _ in out]
        # guard: the dive went through every phase and came back
        self.assertEqual(states[0], 'TRANSECT')
        self.assertIn('HOCKEY_STOP', states)
        self.assertIn('LEG', states)
        self.assertEqual(states[-1], 'TRANSECT')
        self.assertGreater(states.index('LEG'), states.index('HOCKEY_STOP'))
        self.assertIn('TRANSECT', states[states.index('LEG'):])   # resumed after the leg
        self.assertEqual(len(p.publisher.slates), len(out))  # guard: one slate per tick
        p.close_dive_log()
        ticks = by_type(read_log(p._dive)[2], 'tick')
        self.assertEqual(len(ticks), len(out))
        return p, out, ticks

    def test_circle_dive_slate_never_has_go_down(self):
        p, out, _ = self.run_circle_dive()
        for slate in p.publisher.slates:
            self.assertIn('_.InLeg', slate)              # guard: a real hockey slate
            self.assertNotIn('_.GoDown', slate)

    def test_circle_dive_csv_go_down_blank(self):
        _, _, ticks = self.run_circle_dive()
        self.assertEqual({r['go_down'] for r in ticks}, {''})

    def test_circle_search_rows_rudder_preset(self):
        _, out, ticks = self.run_circle_dive()
        search = [(r, s) for r, (c, s) in zip(ticks, out) if c['state'] == 'TRANSECT']
        self.assertGreaterEqual(len(search), 10)          # guard: before and after the leg
        for row, slate in search:
            self.assertEqual(row['in_leg'], '0')
            self.assertEqual(row['rudder_cmd'], '')
            self.assertEqual(row['rudder_preset'], '30')
            self.assertEqual(slate['_.RudderCommand'], 30.0)   # slate value unchanged

    def test_circle_leg_rows_rudder_cmd(self):
        _, out, ticks = self.run_circle_dive()
        legs = [(r, c, s) for r, (c, s) in zip(ticks, out) if c['state'] in ('HOCKEY_STOP', 'LEG')]
        # guard: real leg rows, with the leg rudder (12) and the stop rudder (30)
        self.assertTrue(legs)
        self.assertTrue(all(r['in_leg'] == '1' for r, _, _ in legs))
        self.assertIn(12.0, [s['_.RudderCommand'] for _, _, s in legs])
        self.assertIn(30.0, [s['_.RudderCommand'] for _, _, s in legs])
        for row, cmds, slate in legs:
            self.assertG6(row['rudder_cmd'], slate['_.RudderCommand'])
            self.assertEqual(row['rudder_preset'], '')

    def test_stop_search_rows_rudder_preset_zero(self):
        p, out = self.run_dive()                       # pattern 'stop' (latched id 3)
        ticks = by_type(read_log(p._dive)[2], 'tick')
        search = [(r, s) for r, (c, s) in zip(ticks, out) if c['state'] == 'TRANSECT']
        self.assertGreaterEqual(len(search), 5)       # guard
        for row, slate in search:
            self.assertEqual(row['rudder_cmd'], '')
            self.assertEqual(row['rudder_preset'], '0')
            self.assertEqual(slate['_.RudderCommand'], 0.0)


    def test_latch_header_and_mission_event(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.tick(p, 30.0)                            # pre-latch tick (YAML strategy)
        self.tick(p, 31.0)
        self.assertEqual(slurp(p._dive), '')   # held until the latch
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=1 | 2))
        self.tick(p, 32.0)
        meta, header, rows = read_log(p._dive)
        self.assertEqual(header, COLS_LINE)
        self.assertEqual(meta['schema'], '3')
        self.assertEqual(meta['strategy'], 'hockey_stop')
        self.assertEqual(meta['strategy_id'], '2')
        self.assertEqual(meta['latched'], 'true')
        self.assertEqual(meta['targets'], '|'.join(BATHO_PRAYA))
        self.assertEqual(meta['conf_threshold'], '0.4')
        self.assertEqual(meta['model'], 'weights/test.pt')
        self.assertEqual(meta['deployment'], 'TritonTest')
        self.assertEqual(meta['config'], '')
        self.assertRegex(meta['git_sha'], r'^([0-9a-f]{4,40}|unknown)$')
        self.assertEqual(meta['start_utc'], '2023-11-14T23:36:40Z')
        scfg = json.loads(meta['strategy_cfg'])
        self.assertEqual(scfg['post_detection_pattern'], 'stop')   # merged with the knobs
        self.assertEqual(scfg['transit_speed'], 0.8)               # YAML value kept
        self.assertEqual(meta['columns'], COLS_LINE)
        self.assertEqual(list(meta)[:2], ['schema', 'start_utc'])
        kinds = [(r['row_type'], r['event']) for r in rows]
        self.assertEqual(kinds, [('tick', ''), ('tick', ''),
                                 ('event', 'mission: hockey_stop (id 2); targets: %s; '
                                           'conf 0.4' % '|'.join(BATHO_PRAYA)), ('tick', '')])
        self.assertEqual([r['depth'] for r in by_type(rows, 'tick')], ['30.00', '31.00', '32.00'])

    def test_settle_timeout_latch_writes_header(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.apply_mission_config({'bs_strategy': 2})
        self.assertFalse(p._mission_cfg_latched)
        self.assertEqual(slurp(p._dive), '')
        self.clock.t += BackseatProcessor.MISSION_CFG_SETTLE_SEC
        p.apply_mission_config({})
        self.assertTrue(p._mission_cfg_latched)               # guard: latched by timeout
        meta, _, rows = read_log(p._dive)
        self.assertEqual((meta['latched'], meta['strategy_id']), ('true', '2'))
        self.assertEqual(by_type(rows, 'event')[0]['event'], 'mission: hockey_stop (id 2); targets: Apolemia; conf 0.4')

    def test_no_latch_60s_header(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.tick(p, 30.0)
        self.clock.t += 57.0
        self.tick(p, 31.0)                                     # 59 s: still held
        self.assertEqual(slurp(p._dive), '')
        self.tick(p, 32.0)                                     # 60 s
        meta, _, rows = read_log(p._dive)
        self.assertEqual(meta['latched'], 'false')
        self.assertEqual(meta['strategy'], 'hockey_stop')
        self.assertEqual(meta['strategy_id'], '')
        self.assertEqual(meta['targets'], TARGET)
        self.assertEqual([(r['row_type'], r['event']) for r in rows],
                         [('tick', ''), ('tick', ''),
                          ('event', 'mission: hockey_stop (not latched); targets: Apolemia; conf 0.4'),
                          ('tick', '')])
        # a late latch is still recorded, as an event
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        rows = read_log(p._dive)[2]
        self.assertEqual(rows[-1]['event'], 'mission: hockey_stop (id 2); targets: Apolemia; conf 0.4')
        self.assertEqual(slurp(p._dive).count('# schema'), 1)

    def test_late_latch_event_carries_the_new_targets(self):
        # The 60 s header says latched: false + YAML targets; the late latch changes
        # the targets (_.bs_target_species), so its event row must say so.
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.tick(p, 30.0)
        self.clock.t += dive_log.NO_LATCH_HEADER_S
        self.tick(p, 31.0)
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=8))    # -> Nanomia
        self.assertEqual(p.cfg['target_priorities'], ['Nanomia'])         # guard
        meta, _, rows = read_log(p._dive)
        self.assertEqual((meta['latched'], meta['targets']), ('false', TARGET))
        events = [r['event'] for r in by_type(rows, 'event')]
        self.assertEqual(events, ['mission: hockey_stop (not latched); targets: Apolemia; conf 0.4',
                                  'mission: hockey_stop (id 2); targets: Nanomia; conf 0.4'])
        for e in events:
            self.assertNotIn('#', e)

    def test_mission_event_with_no_target_filter(self):
        cfg = hockey_cfg(self.tmp, 'circle')
        cfg['target_priorities'] = []
        p = self.proc(cfg)
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        self.assertEqual(by_type(read_log(p._dive)[2], 'event')[0]['event'],
                         'mission: hockey_stop (id 2); targets: all; conf 0.4')

    def test_close_writes_header_for_short_unlatched_run(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.tick(p, 30.0)
        p.close_dive_log()
        p.close_dive_log()
        meta, _, rows = read_log(p._dive)
        self.assertEqual(meta['latched'], 'false')
        self.assertEqual([r['row_type'] for r in rows], ['tick', 'event'])

    def test_link_points_at_the_csv(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        link = os.path.join(self.tmp, 'dive.csv')
        self.assertEqual(os.path.realpath(link), os.path.realpath(p._dive.path))
        self.assertFalse(os.path.isabs(os.readlink(link)))


class TestAdaptiveYoyoGoDown(_ProcTest):
    """Regression guard: adaptive_yoyo still sends _.GoDown, and the CSV keeps it."""

    def test_adaptive_yoyo_slate_and_csv_have_go_down(self):
        cfg = hockey_cfg(self.tmp, 'circle')
        cfg['active_strategy'] = 'adaptive_yoyo'
        cfg['adaptive_yoyo'] = {'peak_fraction': 0.5, 'min_depth_limit': 20.0,
                                'max_depth_limit': 100.0, 'pitch_angle': 15.0}
        p = self.proc(cfg)
        out = [self.tick(p, 30.0 + i) for i in range(5)]
        self.assertEqual(len(p.publisher.slates), 5)          # guard: slates went out
        p.close_dive_log()
        ticks = by_type(read_log(p._dive)[2], 'tick')
        self.assertEqual(len(ticks), 5)
        for row, (cmds, slate) in zip(ticks, out):
            self.assertIn(cmds['state'], ('YOYO_DESCENDING', 'YOYO_ASCENDING'))
            self.assertIn('_.GoDown', slate)
            self.assertIn(row['go_down'], ('0', '1'))
            self.assertEqual(int(row['go_down']), slate['_.GoDown'])
            self.assertEqual(row['rudder_preset'], '')
            self.assertEqual(row['in_leg'], '')


class TestDetRows(_ProcTest):
    BOX = (0.1, 0.2, 0.3, 0.4)

    def test_det_rows_only_for_target_classes(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.current_depth, p.lat, p.lon = 44.4, 36.7, -122.1
        self.tick(p, 44.4)
        self.clock.t += 0.5
        p.handle_detection_list('DETECTION_LIST', det_msg(
            [(TARGET, 0.91, self.BOX), ('fish', 0.99, self.BOX), ('Nanomia', 0.8, self.BOX),
             (TARGET, 0.45, (0.5, 0.6, 0.7, 0.8))], utime=1700000000123456, seq=99))
        p.handle_detection_list('DETECTION_LIST', det_msg([], seq=100))   # n = 0 frame
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        dets = by_type(read_log(p._dive)[2], 'det')
        self.assertEqual([(d['class'], d['conf']) for d in dets], [(TARGET, '0.910'), (TARGET, '0.450')])
        d = dets[0]
        self.assertEqual((d['frame_utime'], d['det_seq']), ('1700000000123456', '99'))
        self.assertEqual((d['x0'], d['y0'], d['x1'], d['y1']), ('0.1000', '0.2000', '0.3000', '0.4000'))
        self.assertEqual((d['depth'], d['lat'], d['lon'], d['state']),
                         ('44.40', '36.7000000', '-122.1000000', 'TRANSECT'))
        self.assertEqual(d['t'], '%.3f' % (EPOCH + 5001.5))     # receipt wall time
        self.assertEqual((d['speed_cmd'], d['target_count'], d['event']), ('', '', ''))

    def test_prelatch_dets_filtered_with_latched_targets(self):
        # YAML targets = [Apolemia]; the mission's _.bs_target_species latches [Nanomia].
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.assertEqual(p.cfg['target_priorities'], [TARGET])      # guard: YAML list
        msg = det_msg([(TARGET, 0.9, self.BOX), ('Nanomia', 0.8, self.BOX), ('fish', 0.7, self.BOX)],
                      seq=1)
        p.handle_detection_list('DETECTION_LIST', msg)              # before the latch
        self.tick(p, 40.0)
        p.handle_detection_list('DETECTION_LIST', msg)              # before the latch
        p.apply_mission_config(dict(KNOBS_HOCKEY, bs_target_species=8))    # -> Nanomia
        self.assertEqual(p.cfg['target_priorities'], ['Nanomia'])  # guard: mask applied
        meta, _, rows = read_log(p._dive)
        self.assertEqual(meta['targets'], 'Nanomia')
        self.assertEqual([d['class'] for d in by_type(rows, 'det')], ['Nanomia', 'Nanomia'])
        # order kept: det, tick, det, mission event
        self.assertEqual([r['row_type'] for r in rows], ['det', 'tick', 'det', 'event'])
        # after the latch the filter is immediate
        p.handle_detection_list('DETECTION_LIST', det_msg(
            [(TARGET, 0.9, self.BOX), ('Nanomia', 0.7, self.BOX)], seq=2))
        p._accum_counts = {TARGET: 5, 'Nanomia': 2}                 # tick filter: same list
        self.tick(p, 50.0)
        rows = read_log(p._dive)[2]
        self.assertEqual([(d['class'], d['det_seq']) for d in by_type(rows, 'det')],
                         [('Nanomia', '1'), ('Nanomia', '1'), ('Nanomia', '2')])
        self.assertEqual(by_type(rows, 'tick')[-1]['target_count'], '2')

    def test_no_latch_header_fired_by_det_message_filters_it(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.handle_detection_list('DETECTION_LIST', det_msg([('fish', 0.7, self.BOX)], seq=1))
        self.clock.t += dive_log.NO_LATCH_HEADER_S
        p.handle_detection_list('DETECTION_LIST', det_msg(
            [('fish', 0.7, self.BOX), (TARGET, 0.9, self.BOX), ('fish', 0.6, self.BOX)], seq=2))
        meta, _, rows = read_log(p._dive)
        self.assertEqual(meta['latched'], 'false')                 # guard: 60 s header
        self.assertEqual([(r['row_type'], r['class']) for r in rows],
                         [('event', ''), ('det', TARGET)])

    def test_prelatch_dets_empty_target_list_keeps_all(self):
        cfg = hockey_cfg(self.tmp, 'circle')
        cfg['target_priorities'] = []
        p = self.proc(cfg)
        p.handle_detection_list('DETECTION_LIST', det_msg(
            [(TARGET, 0.9, self.BOX), ('fish', 0.7, self.BOX)]))
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        self.assertEqual([d['class'] for d in by_type(read_log(p._dive)[2], 'det')], [TARGET, 'fish'])

    def test_bad_detection_list_bytes_ignored(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.handle_detection_list('DETECTION_LIST', b'garbage-not-lcm')
        p.close_dive_log()
        self.assertEqual(by_type(read_log(p._dive)[2], 'det'), [])


def counts_msg(counts):
    """{class: count} -> encoded per_class_count_t (the PER_CLASS_COUNT payload)."""
    m = per_class_count_t()
    m.timestamp = 1
    m.inference_hz = 2.0
    m.class_counts = []
    for name, c in counts.items():
        cc = class_count_t()
        cc.class_name = name
        cc.count = int(c)
        m.class_counts.append(cc)
    m.num_classes = len(m.class_counts)
    return m.encode()


def parse_counts(cell):
    """'name:count|name:count' -> {name: int}. Every entry must have exactly one ':'."""
    if cell == '':
        return {}
    out = {}
    for entry in cell.split('|'):
        assert entry.count(':') == 1, 'malformed counts entry %r in %r' % (entry, cell)
        name, _, c = entry.partition(':')
        assert name not in out, 'duplicate name %r in %r' % (name, cell)
        out[name] = int(c)
    return out


class TestCountsColumn(_ProcTest):
    """`counts` on tick rows: all-class detections since the previous tick."""
    BOX = (0.1, 0.2, 0.3, 0.4)

    def latched(self, cfg=None):
        p = self.proc(cfg or hockey_cfg(self.tmp, 'circle'))
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        self.assertTrue(p._mission_cfg_latched)                     # guard: header written
        self.assertEqual(p.cfg['target_priorities'], [TARGET])      # guard: krill is not a target
        return p

    def send(self, p, counts):
        p.handle_counts_msg('PER_CLASS_COUNT', counts_msg(counts))

    def ticks(self, p):
        return by_type(read_log(p._dive)[2], 'tick')

    def test_column_after_target_count_schema_3(self):
        self.assertEqual(dive_log.SCHEMA, 3)
        cols = list(dive_log.COLUMNS)
        self.assertEqual(cols.index('counts'), cols.index('target_count') + 1)
        self.assertIn('counts', dive_log.UNITS)
        p = self.latched()
        self.tick(p, 30.0)
        meta, header, _ = read_log(p._dive)
        self.assertEqual(meta['schema'], '3')
        self.assertEqual(header.split(',').index('counts'), header.split(',').index('target_count') + 1)

    def test_non_target_class_in_counts_but_no_det_row(self):
        p = self.latched()
        self.tick(p, 30.0)
        sent = {'krill': 5, TARGET: 2}
        self.send(p, sent)
        dets = [(TARGET, 0.9, self.BOX), ('krill', 0.8, self.BOX), ('krill', 0.7, self.BOX)]
        self.assertIn('krill', [d[0] for d in dets])                # guard: krill really sent
        p.handle_detection_list('DETECTION_LIST', det_msg(dets))
        self.tick(p, 31.0)
        rows = read_log(p._dive)[2]
        ticks = by_type(rows, 'tick')
        self.assertEqual(len(ticks), 2)
        self.assertEqual(ticks[-1]['counts'], 'Apolemia:2|krill:5')
        self.assertEqual(ticks[-1]['target_count'], '2')            # targets only, as before
        self.assertEqual([d['class'] for d in by_type(rows, 'det')], [TARGET])
        for r in rows:                                              # tick rows only
            if r['row_type'] != 'tick':
                self.assertEqual(r['counts'], '')

    def test_tick_sums_equal_sent_totals(self):
        p = self.latched()
        classes = [TARGET, 'krill', 'Praya dubia', 'Bathochordaeus inner filter', 'Nanomia']
        totals = {}
        n_ticks = 12
        for k in range(n_ticks):
            for m in range(k % 4):                                  # 0..3 messages per tick
                msg = {c: (k + m + i) % 3 for i, c in enumerate(classes)}   # zeros included
                self.send(p, msg)
                for c, n in msg.items():
                    totals[c] = totals.get(c, 0) + n
            self.tick(p, 30.0 + k)
        ticks = self.ticks(p)
        self.assertEqual(len(ticks), n_ticks)                       # guard: every tick logged
        self.assertGreater(totals.get('krill', 0), 0)               # guard: non-target sent
        self.assertGreater(totals.get(TARGET, 0), 0)
        parsed = [parse_counts(r['counts']) for r in ticks]
        sums = {}
        for d in parsed:
            for c, n in d.items():
                sums[c] = sums.get(c, 0) + n
        self.assertEqual(sums, {c: n for c, n in totals.items() if n})
        self.assertEqual(sum(int(r['target_count']) for r in ticks), totals[TARGET])
        self.assertIn('', [r['counts'] for r in ticks])              # ticks with no message
        for d in parsed:
            self.assertNotIn(0, d.values())                         # non-zero only
            self.assertEqual(list(d), sorted(d))                    # sorted by name

    def test_blank_when_none_and_reset_after_each_tick(self):
        p = self.latched()
        self.tick(p, 30.0)                                          # no message
        self.send(p, {'krill': 0, TARGET: 0})                       # only zeros
        self.tick(p, 31.0)
        self.send(p, {'krill': 2})
        self.send(p, {'krill': 1})
        self.tick(p, 32.0)
        self.tick(p, 33.0)                                          # nothing new: no double count
        self.send(p, {'krill': 4})
        self.tick(p, 34.0)
        self.assertEqual([r['counts'] for r in self.ticks(p)], ['', '', 'krill:3', '', 'krill:4'])

    def test_counts_integral_and_fractional_values(self):
        p = self.latched()
        p._accum_counts = {'krill': 2.0, 'Nanomia': 1.5}
        self.tick(p, 30.0)
        self.assertEqual(self.ticks(p)[-1]['counts'], 'Nanomia:1.5|krill:2')

    def test_names_with_spaces_round_trip(self):
        p = self.latched()
        self.send(p, {'Praya dubia': 1, 'Bathochordaeus inner filter': 4})
        self.tick(p, 30.0)
        cell = self.ticks(p)[-1]['counts']
        self.assertEqual(cell, 'Bathochordaeus inner filter:4|Praya dubia:1')
        self.assertEqual(parse_counts(cell), {'Praya dubia': 1, 'Bathochordaeus inner filter': 4})

    def test_separator_chars_in_name_do_not_corrupt_cell(self):
        p = self.latched()
        sent = {'bad:name': 1, 'pipe|name': 2, 'krill': 5}
        self.send(p, sent)
        self.assertEqual(p._accum_counts, sent)                     # guard: names reached the processor
        self.tick(p, 30.0)
        cell = self.ticks(p)[-1]['counts']
        self.assertEqual(parse_counts(cell), {'bad_name': 1, 'pipe_name': 2, 'krill': 5})

    def test_format_counts_unit(self):
        f = dive_log.format_counts
        self.assertEqual(f({}), '')
        self.assertEqual(f({'krill': 0, 'x': 0.0}), '')
        self.assertEqual(f({'krill': 5, 'Apolemia': 2}), 'Apolemia:2|krill:5')
        self.assertEqual(f({'a:b': 1, 'a|b': 2, 'c': 3}), 'a_b:3|c:3')   # merged after replacing
        self.assertEqual(f({'k': 3.0, 'n': 0.25}), 'k:3|n:0.25')

    def test_strategy_input_unchanged(self):
        p = self.latched()
        seen = []
        real = p.strategy.update

        def spy(depth, raw, **kw):
            seen.append(dict(raw))
            return real(depth, raw, **kw)
        p.strategy.update = spy
        self.send(p, {'krill': 5, TARGET: 2})
        self.tick(p, 30.0)
        self.assertEqual(seen, [{TARGET: 2}])                       # targets only, as before
        self.assertEqual(self.ticks(p)[-1]['counts'], 'Apolemia:2|krill:5')

    def test_virtual_sensor_counts_reach_column(self):
        from backseat_app.virtual_sensor.virtual_sensor_node import VirtualSensorNode
        cfg = hockey_cfg(self.tmp, 'circle')
        vs_cfg = {'target_priorities': ['krill'], 'virtual_sensor': {'model': 'smooth'},
                  'virtual_sensor_rate_hz': 1.0}

        class Bus:
            def __init__(self):
                self.sent = []

            def subscribe(self, *a):
                pass

            def publish(self, channel, data):
                self.sent.append((channel, data))
        bus = Bus()
        vs = VirtualSensorNode(bus, vs_cfg)
        p = self.latched(cfg)
        totals = {}
        for k in range(5):
            vs.current_depth = 100.0 + 20 * k
            self.clock.t += 1.0
            vs._maybe_publish()
            for channel, data in bus.sent:
                self.assertEqual(channel, 'PER_CLASS_COUNT')
                p.handle_counts_msg(channel, data)
                for cc in per_class_count_t.decode(data).class_counts:
                    totals[cc.class_name] = totals.get(cc.class_name, 0) + cc.count
            bus.sent = []
            self.tick(p, 30.0 + k)
        self.assertGreater(totals.get('krill', 0), 0)               # guard: sensor produced counts
        ticks = self.ticks(p)
        self.assertEqual(len(ticks), 5)
        self.assertEqual(sum(parse_counts(r['counts']).get('krill', 0) for r in ticks),
                         totals['krill'])


class TestExpandingDonutProcessor(_ProcTest):
    """Real app_cfg.yaml, with the trigger pinned to 'detection' (the shipped YAML may
    say 'profile'), dir/link left at '' -> conftest's temp REPO_ROOT, not the repo."""

    def test_donut_trigger_band_and_spiral(self):
        with open(REAL_CFG) as f:
            cfg = yaml.safe_load(f)
        cfg.update({'telemetry_dir': self.tmp, 'active_strategy': 'expanding_donut',
                    'state_syslog_interval_s': 0})
        cfg['expanding_donut']['trigger'] = 'detection'   # this test drives the hockey stop
        p = self.proc(cfg)
        self.assertTrue(p._dive.path.startswith(os.path.join(dive_log.REPO_ROOT, 'dive_logs')))
        out = [self.tick(p, 40.0 + i) for i in range(3)]
        out.append(self.tick(p, 45.0, count=1, cls=cfg['target_priorities'][0]))   # real target
        out += [self.tick(p, 45.0 + 0.2 * i) for i in range(25)]
        states = [c['state'] for c, _ in out]
        self.assertIn('HOCKEY_STOP', states)
        self.assertIn('SPIRAL', states)                     # guard: stop finished
        p.close_dive_log()
        meta, _, rows = read_log(p._dive)
        self.assertEqual(meta['strategy'], 'expanding_donut')
        ticks = by_type(rows, 'tick')
        self.assertEqual(len(ticks), len(out))
        for row, (cmds, slate) in zip(ticks, out):
            self.assertEqual(row['state'], cmds['state'])
            self.assertG6(row['speed_cmd'], slate['_.speed_command'])
            self.assertG6(row['rudder_cmd'], slate['_.RudderCommand'])
            self.assertEqual(row['rudder_preset'], '')      # in_leg None: no pre-set column
            self.assertEqual(int(row['go_down']), slate['_.GoDown'])
            self.assertEqual((row['in_leg'], row['leg_depth']), ('', ''))
            if cmds['state'] in ('HOCKEY_STOP', 'SPIRAL'):
                self.assertG6(row['circle_min'], slate['_.CircleMinDepth'])
                self.assertG6(row['circle_max'], slate['_.CircleMaxDepth'])
                self.assertEqual((float(row['band_min']), float(row['band_max'])), (40.0, 50.0))
            else:
                self.assertEqual((row['circle_min'], row['circle_max']), ('', ''))
                self.assertNotIn('_.CircleMinDepth', slate)
                self.assertEqual((row['band_min'], row['band_max']), ('20', '100'))
        events = [r['event'] for r in by_type(rows, 'event')]
        self.assertTrue([e for e in events if e.startswith('trigger')], events)
        self.assertIn('YOYO_DESCENDING -> HOCKEY_STOP', events)
        self.assertIn('HOCKEY_STOP -> SPIRAL', events)
        for slate in p.publisher.slates:
            self.assertFalse([k for k in slate if 'event' in k.lower()])


class TestDiveLogConfig(_ProcTest):
    def test_absent_block_creates_nothing(self):
        cfg = hockey_cfg(self.tmp, 'circle')
        del cfg['dive_log']
        p = self.proc(cfg)
        self.tick(p, 30.0)
        self.assertIsNone(p._dive)
        self.assertFalse(os.path.lexists(os.path.join(self.tmp, 'dive_logs')))
        self.assertFalse(os.path.lexists(os.path.join(dive_log.REPO_ROOT, 'dive_logs')))
        self.assertFalse(os.path.lexists(os.path.join(dive_log.REPO_ROOT, 'dive.csv')))
        p.handle_detection_list('DETECTION_LIST', det_msg([(TARGET, 0.9, (0, 0, 1, 1))]))

    def test_enabled_false_creates_nothing(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle', enabled=False))
        self.tick(p, 30.0)
        self.assertIsNone(p._dive)
        self.assertFalse(os.path.lexists(os.path.join(self.tmp, 'dive_logs')))

    def test_real_cfg_writes_under_patched_repo_root(self):
        with open(REAL_CFG) as f:
            cfg = yaml.safe_load(f)
        cfg['telemetry_dir'] = self.tmp
        p = self.proc(cfg)
        root = dive_log.REPO_ROOT
        self.assertNotEqual(os.path.abspath(root), _repo)
        self.assertEqual(os.path.dirname(p._dive.path), os.path.join(root, 'dive_logs'))
        self.assertTrue(os.path.islink(os.path.join(root, 'dive.csv')))

    def test_unwritable_dir_processor_runs(self):
        blocker = os.path.join(self.tmp, 'a_file')
        open(blocker, 'w').close()
        with self.assertLogs('backseat_app.dive_log', level='ERROR'):
            p = self.proc(hockey_cfg(self.tmp, 'circle', dir=os.path.join(blocker, 'x')))
        cmds, slate = self.tick(p, 30.0)
        self.assertEqual(cmds['state'], 'TRANSECT')
        self.assertIn('_.InLeg', slate)

    def test_dive_log_exception_never_breaks_publish(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p._dive.row = mock.Mock(side_effect=RuntimeError('disk on fire'))
        caller = threading.get_ident()
        with CaptureLogs() as cap:
            for i in range(150):
                cmds, slate = self.tick(p, 30.0 + 0.1 * i)
                self.assertIn('_.InLeg', slate)
            p.handle_detection_list('DETECTION_LIST', det_msg([(TARGET, 0.9, (0, 0, 1, 1))]))
            self.assertEqual(len(p.publisher.slates), 150)
            self.assertGreaterEqual(p._dive.row.call_count, 150)   # guard: it did raise
            self.assertEqual(p._dive.caller_errors, 151)            # counted
            p.close_dive_log()                                      # writer reports on exit
        # (the 60 s header wakes the writer, so it may also report an earlier total)
        self.assertEqual([r for r in cap.records if r.thread == caller], [])   # never logged here
        logged = [r for r in cap.records if 'error(s)' in r.getMessage()]
        self.assertTrue(logged, [r.getMessage() for r in cap.records])
        self.assertIn('151 error(s)', logged[-1].getMessage())
        self.assertIn('disk on fire', logged[-1].getMessage())

    def test_config_path_in_header(self):
        cfg = hockey_cfg(self.tmp, 'circle')
        cfg['_config_path'] = '/etc/some#cfg.yaml'
        p = self.proc(cfg)
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        self.assertEqual(read_log(p._dive)[0]['config'], '/etc/someNo.cfg.yaml')


def _plot_is_marker():
    """tools/plot_dive_csv.is_marker: an event it marks is drawn as a state change/trigger."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('_plot_dive_csv', PLOT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.is_marker


class TestExtraVarUnitFunctions(unittest.TestCase):
    """dive_log.extra_var_value / unit_kind / unit_event: convert by the received unit."""
    RAD = ('radian', 'radians', 'rad', 'Radian ', ' RAD\t', 'Radians')
    DEG = ('degree', 'degrees', 'deg', 'arcdeg', 'DEG', ' Degree ', 'ArcDeg')
    UNKNOWN = ('n/a', '', '  ', None, 'm', 'deg/s', 'radianx', 'rad/s', 7)

    def test_radian_converted_to_degrees(self):
        for u in self.RAD:
            for col in ('rudder_angle', 'elevator_angle'):
                self.assertAlmostEqual(dive_log.extra_var_value(col, 0.2618, u), 15.0, places=3)
                self.assertAlmostEqual(dive_log.extra_var_value(col, math.radians(-15.0), u),
                                       -15.0, places=9)

    def test_degree_passes_through(self):
        for u in self.DEG:
            # 15.0 converted as rad would be ~859.4: the exact equality is not vacuous.
            self.assertEqual(dive_log.extra_var_value('rudder_angle', 15.0, u), 15.0, u)
            self.assertEqual(dive_log.extra_var_value('elevator_angle', -3.5, u), -3.5, u)

    def test_unknown_unit_writes_raw_value(self):
        for u in self.UNKNOWN:
            self.assertEqual(dive_log.extra_var_value('rudder_angle', 0.2618, u), 0.2618, repr(u))

    def test_none_value_stays_none(self):
        for u in self.RAD + self.DEG + self.UNKNOWN:
            self.assertIsNone(dive_log.extra_var_value('rudder_angle', None, u))

    def test_unit_kind(self):
        for u in self.RAD:
            self.assertEqual(dive_log.unit_kind(u), 'rad', repr(u))
        for u in self.DEG:
            self.assertEqual(dive_log.unit_kind(u), 'deg', repr(u))
        for u in self.UNKNOWN:
            self.assertIsNone(dive_log.unit_kind(u), repr(u))

    def test_unit_event_text(self):
        self.assertEqual(dive_log.unit_event('rudder_angle', 'radian'),
                         'unit rudder_angle=radian; converted to deg')
        self.assertEqual(dive_log.unit_event('rudder_angle', 'Radian '),
                         'unit rudder_angle=Radian; converted to deg')
        self.assertEqual(dive_log.unit_event('elevator_angle', 'degree'),
                         'unit elevator_angle=degree; written as received')
        self.assertEqual(dive_log.unit_event('rudder_angle', 'n/a'),
                         "unit rudder_angle='n/a' unknown; raw value written")
        self.assertEqual(dive_log.unit_event('rudder_angle', None),
                         'unit rudder_angle=None unknown; raw value written')

    def test_unit_events_are_not_plot_markers(self):
        # plot_dive_csv draws any event with '->' (or 'trigger...') as a state change.
        is_marker = _plot_is_marker()
        self.assertTrue(is_marker('A -> B'))                     # guard: the real function
        for u in self.RAD + self.DEG + self.UNKNOWN:
            self.assertFalse(is_marker(dive_log.unit_event('rudder_angle', u)), repr(u))

    def test_unit_with_arrow_is_never_a_plot_marker(self):
        # An unknown unit comes from the bus verbatim; '->' in it must not reach the event.
        is_marker = _plot_is_marker()
        for u in ('furlong->degree', '->', '-->', '->->', '- ->', 'a->b->c', '-->>'):
            text = dive_log.unit_event('rudder_angle', u)
            self.assertTrue(text.startswith('unit rudder_angle='), text)
            self.assertNotIn('->', text, repr(u))
            self.assertFalse(is_marker(text), text)
        self.assertEqual(dive_log.unit_event('rudder_angle', 'furlong->degree'),
                         "unit rudder_angle='furlong- >degree' unknown; raw value written")

    def test_unknown_column_raises(self):
        with self.assertRaises(KeyError):
            dive_log.extra_var_value('depth', 1.0, 'deg')


class _FakeLc:
    """Captures what LcmPublisher.publish sends."""

    def __init__(self):
        self.sent = []

    def publish(self, channel, data):
        self.sent.append((channel, data))


class TestExtraVars(_ProcTest):
    def _slate(self, p, items, ms, units=None):
        """Fake decoded slate. units: {name: unit}; a name not in it has no .unit."""
        units = units or {}
        msg = SimpleNamespace(epochMillisec=ms)

        def item(name):
            it = SimpleNamespace(data=[items[name]])
            if name in units:
                it.unit = units[name]
            return it
        p.decode = lambda data: msg
        p.get_item_names = lambda decoded: list(items)
        p.get_variable = lambda name, decoded: item(name)
        p.handle_slate_msg('_', b'ignored')

    def _real_proc(self):
        with open(REAL_CFG) as f:
            cfg = yaml.safe_load(f)
        cfg.update({'telemetry_dir': self.tmp, 'state_syslog_interval_s': 0})
        p = self.proc(cfg)
        p.strategy_tick_min_interval = 0.0
        return p

    def _angles(self, p, n, rudder, r_unit, elev, e_unit, ms0):
        for i in range(n):
            self._slate(p, {'depth': 33.0 + i, 'platform_rudder_angle': rudder,
                            'platform_elevator_angle': elev}, ms0 + 1000 * i,
                        units={'platform_rudder_angle': r_unit, 'platform_elevator_angle': e_unit})

    @staticmethod
    def _unit_events(rows):
        return [r['event'] for r in by_type(rows, 'event') if r['event'].startswith('unit ')]

    def test_default_extra_vars_values_stay_blank(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.strategy_tick_min_interval = 0.0
        self._slate(p, {'depth': 33.0, 'latitude': 36.5, 'longitude': -122.5,
                        'X.rudder': 4.5}, 1000, units={'X.rudder': 'radian'})
        p.close_dive_log()
        rows = read_log(p._dive)[2]
        tick = by_type(rows, 'tick')[0]
        self.assertEqual((tick['depth'], tick['lat']), ('33.00', '36.5000000'))
        self.assertEqual((tick['rudder_angle'], tick['elevator_angle']), ('', ''))
        self.assertEqual(self._unit_events(rows), [])

    def test_extra_vars_land_in_their_columns(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle',
                                 extra_vars={'rudder_angle': 'X.rudder', 'elevator_angle': 'X.elev'}))
        p.strategy_tick_min_interval = 0.0
        self._slate(p, {'X.rudder': 0.1, 'X.elev': -0.05}, 999,          # no depth: no tick
                    units={'X.rudder': 'radian', 'X.elev': 'rad'})
        self._slate(p, {'depth': 33.0}, 1000)
        p.close_dive_log()
        tick = by_type(read_log(p._dive)[2], 'tick')
        self.assertEqual(len(tick), 1)
        # rad on the slate -> deg in the CSV (same unit as rudder_cmd)
        self.assertEqual((tick[0]['rudder_angle'], tick[0]['elevator_angle']), ('5.72958', '-2.86479'))
        self.assertEqual(tick[0]['fs_t'], '1.000')

    def test_real_cfg_rudder_elevator_in_degrees(self):
        p = self._real_proc()
        self._slate(p, {'depth': 33.0, 'platform_rudder_angle': 0.1,
                        'platform_elevator_angle': -0.15}, 1000,
                    units={'platform_rudder_angle': 'radian', 'platform_elevator_angle': 'radian'})
        p.close_dive_log()
        meta, _, rows = read_log(p._dive)
        tick = by_type(rows, 'tick')[0]
        self.assertEqual((tick['rudder_angle'], tick['elevator_angle']), ('5.72958', '-8.59437'))
        self.assertEqual(meta['units'], UNITS)

    def test_radian_unit_converted(self):
        p = self._real_proc()
        self._angles(p, 1, 0.2618, 'radian', -0.0436, 'Radian ', 1000)
        p.close_dive_log()
        tick = by_type(read_log(p._dive)[2], 'tick')[0]
        self.assertAlmostEqual(float(tick['rudder_angle']), 15.0, places=2)
        self.assertAlmostEqual(float(tick['elevator_angle']), -2.498, places=2)

    def test_degree_unit_written_as_received(self):
        p = self._real_proc()
        self._angles(p, 1, 15.0, 'degree', -3.5, 'DEG', 1000)
        p.close_dive_log()
        tick = by_type(read_log(p._dive)[2], 'tick')[0]
        self.assertEqual((tick['rudder_angle'], tick['elevator_angle']), ('15', '-3.5'))

    def test_missing_unit_attribute_is_unknown(self):
        p = self._real_proc()
        self._slate(p, {'depth': 33.0, 'platform_rudder_angle': 0.25}, 1000)   # no .unit
        p.close_dive_log()
        rows = read_log(p._dive)[2]
        self.assertEqual(by_type(rows, 'tick')[0]['rudder_angle'], '0.25')
        self.assertEqual(self._unit_events(rows),
                         ['unit rudder_angle=None unknown; raw value written'])

    def test_unknown_unit_raw_and_warns_once(self):
        p = self._real_proc()
        caller = threading.get_ident()
        with CaptureLogs() as cap:
            self._angles(p, 5, 15.0, 'degree', -0.05, 'n/a', 1000)
            p.close_dive_log()
        rows = read_log(p._dive)[2]
        ticks = by_type(rows, 'tick')
        self.assertEqual(len(ticks), 5)                                 # guard: 5 ticks
        self.assertEqual([t['elevator_angle'] for t in ticks], ['-0.05'] * 5)
        self.assertEqual([t['rudder_angle'] for t in ticks], ['15'] * 5)
        warns = [r for r in cap.records if 'elevator' in r.getMessage()]
        self.assertEqual(len(warns), 1, [r.getMessage() for r in cap.records])
        self.assertEqual(warns[0].levelno, logging.WARNING)
        self.assertIn("'n/a'", warns[0].getMessage())
        self.assertNotIn('rudder', ' '.join(r.getMessage() for r in cap.records))
        self.assertEqual([r for r in cap.records if r.thread == caller], [])   # never logged here

    def test_warn_once_per_column_and_unit(self):
        p = self._real_proc()
        with CaptureLogs() as cap:
            self._angles(p, 2, 1.0, 'degree', 0.1, 'n/a', 1000)
            self._angles(p, 2, 1.0, 'degree', 0.1, 'm', 3000)
            self._angles(p, 2, 1.0, 'degree', 0.1, 'n/a', 5000)
            p.close_dive_log()
        rows = read_log(p._dive)[2]
        self.assertEqual(len(by_type(rows, 'tick')), 6)                 # guard
        warns = sorted(r.getMessage() for r in cap.records if 'elevator' in r.getMessage())
        self.assertEqual(len(warns), 2, warns)
        self.assertIn("'m'", warns[0])
        self.assertIn("'n/a'", warns[1])
        self.assertEqual([e for e in self._unit_events(rows) if 'elevator' in e], [
            "unit elevator_angle='n/a' unknown; raw value written",
            "unit elevator_angle='m' unknown; raw value written",
            "unit elevator_angle='n/a' unknown; raw value written"])

    def test_warning_retried_when_not_queued(self):
        p = self._real_proc()
        real_warn = p._dive.warn
        calls, answers = [], [False]

        def fake_warn(text):                 # first try: queue full; then the real warn
            calls.append(text)
            if answers:
                self.assertNotIn(('elevator_angle', 'n/a'), p._extra_units_warned)
                return answers.pop(0)
            return real_warn(text)
        p._dive.warn = fake_warn
        with CaptureLogs() as cap:
            self._angles(p, 4, 1.0, 'degree', 0.1, 'n/a', 1000)
            p.close_dive_log()
        rows = read_log(p._dive)[2]
        self.assertEqual(len(by_type(rows, 'tick')), 4)                 # guard
        self.assertEqual(p._dive.caller_errors, 0)                       # guard: no hidden error
        self.assertEqual(len(calls), 2, calls)                           # tick 1 fails, tick 2 queues
        self.assertIn(('elevator_angle', 'n/a'), p._extra_units_warned)
        warns = [r.getMessage() for r in cap.records if 'elevator' in r.getMessage()]
        self.assertEqual(len(warns), 1, warns)
        self.assertEqual([e for e in self._unit_events(rows) if 'elevator' in e],
                         ["unit elevator_angle='n/a' unknown; raw value written"])

    def test_unit_event_on_first_sight_and_change_only(self):
        p = self._real_proc()
        p.lat, p.lon = 36.7, -122.0
        self._angles(p, 3, 0.2618, 'radian', 1.0, 'degree', 1000)
        self._angles(p, 3, 15.0, 'degree', 1.0, 'degree', 4000)
        p.close_dive_log()
        rows = read_log(p._dive)[2]
        ticks = by_type(rows, 'tick')
        self.assertEqual(len(ticks), 6)                                 # guard
        self.assertEqual(self._unit_events(rows), [
            'unit elevator_angle=degree; written as received',
            'unit rudder_angle=radian; converted to deg',
            'unit rudder_angle=degree; written as received'])
        for t in ticks:
            self.assertAlmostEqual(float(t['rudder_angle']), 15.0, places=2)
            self.assertEqual(t['elevator_angle'], '1')
        # The event comes just before the first tick with the new unit, with the vehicle fields.
        i = next(i for i, r in enumerate(rows) if r['event'] == 'unit rudder_angle=degree; written as received')
        nxt = next(r for r in rows[i + 1:] if r['row_type'] == 'tick')
        self.assertEqual(nxt['depth'], '33.00')                         # first tick of 2nd batch
        self.assertEqual(rows[i]['depth'], '33.00')
        self.assertEqual(rows[i]['lat'], '36.7000000')
        prev = [r for r in rows[:i] if r['row_type'] == 'tick']
        self.assertEqual(len(prev), 3)

    def test_real_lcm_message_degree_unit(self):
        """Real LrauvLcmMessage bytes (LcmPublisher) through the real decode path."""
        lc = _FakeLc()
        pub = LcmPublisher(lc)
        pub.add_variable('depth', 33.0, 'meter')
        pub.add_variable('latitude', 36.703189, 'degree')
        pub.add_variable('longitude', -122.034382, 'degree')
        pub.add_variable('platform_rudder_angle', 15.0, 'degree')
        pub.add_variable('platform_elevator_angle', 0.2618, 'radian')
        pub.timestamp(1700000000000)
        self.assertTrue(pub.publish('Universal'))
        p = self._real_proc()
        self.assertNotIn('decode', vars(p))                              # guard: real decode
        p.handle_slate_msg('Universal', lc.sent[0][1])
        p.close_dive_log()
        rows = read_log(p._dive)[2]
        ticks = by_type(rows, 'tick')
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0]['rudder_angle'], '15')
        self.assertAlmostEqual(float(ticks[0]['elevator_angle']), 15.0, places=2)
        self.assertEqual(ticks[0]['lat'], '36.7031890')
        self.assertEqual(self._unit_events(rows), [
            'unit elevator_angle=radian; converted to deg',
            'unit rudder_angle=degree; written as received'])


class TestMainWiring(unittest.TestCase):
    """BackseatApp needs a live Supervisor/LCM, so check main.py's source."""

    def setUp(self):
        with open(os.path.join(_repo, 'backseat_app', 'main.py')) as f:
            self.src = f.read()

    def test_detection_list_handler_registered(self):
        self.assertIn("self.cfg.get('lcm_detection_list_channel', 'DETECTION_LIST'): "
                      "self.processor.handle_detection_list", self.src)

    def test_request_uses_slate_request_names(self):
        self.assertIn("self.request_slate(dive_log.slate_request_names(self.cfg))", self.src)
        self.assertNotIn("self.request_slate(self.cfg['lrauv_data'])", self.src)

    def test_close_in_spin_finally_after_trigger_disable(self):
        finally_block = self.src.split('        finally:', 1)[1].split('        # power down', 1)[0]
        self.assertEqual(finally_block.count('self.processor.close_dive_log()'), 1)
        pos = {k: finally_block.index(k) for k in (
            'self.tc.trig_disable()', 'self.tc.boost_disable()',
            'self.processor.close_dive_log()', 'self.stop_ptvr()')}
        self.assertLess(pos['self.tc.trig_disable()'], pos['self.processor.close_dive_log()'])
        self.assertLess(pos['self.tc.boost_disable()'], pos['self.processor.close_dive_log()'])
        self.assertLess(pos['self.processor.close_dive_log()'], pos['self.stop_ptvr()'])
        # not inside the `if self.tc:` block (it must run without a TritonControl too)
        line = [ln for ln in finally_block.splitlines() if 'close_dive_log' in ln][0]
        trig = [ln for ln in finally_block.splitlines() if 'trig_disable' in ln][0]
        self.assertLess(len(line) - len(line.lstrip()), len(trig) - len(trig.lstrip()))


class TestStrategyEvents(unittest.TestCase):
    """cmds['event'] from the strategies not driven through the processor above."""

    def test_adaptive_yoyo_flip_causes(self):
        from backseat_app.sampling_strategies.adaptive_yoyo import AdaptiveYoyoStrategy
        cfg = {'target_priorities': [], 'adaptive_yoyo': {
            'peak_fraction': 0.5, 'min_peak_threshold': 1.0, 'min_depth_limit': 10.0,
            'max_depth_limit': 100.0, 'pitch_angle': 15.0, 'smoothing_method': 'none'}}
        s = AdaptiveYoyoStrategy(cfg)
        c = [s.update(50.0, 0), s.update(50.0, 3), s.update(50.0, 0)]
        self.assertEqual([x['state'] for x in c], ['YOYO_DESCENDING'] * 2 + ['YOYO_ASCENDING'])
        self.assertNotIn('event', c[0])
        self.assertNotIn('event', c[1])
        self.assertEqual(c[2]['event'],
                         'flip to ascent: signal edge (smoothed 0.00 < 0.5 x peak 3.00)')
        for depth in (49.0, 48.0):                             # climb: turn confirmed, re-armed
            s.update(depth, 0)
        c = s.update(5.0, 0)                                   # above min_depth_limit
        self.assertEqual((c['state'], c['event']), ('YOYO_DESCENDING', 'flip to descent: min depth limit'))
        for depth in (6.0, 7.0, 8.0, 9.0):                     # dive: turn confirmed, re-armed
            s.update(depth, 0)
        c = s.update(100.0, 0)
        self.assertEqual((c['state'], c['event']), ('YOYO_ASCENDING', 'flip to ascent: max depth limit'))

    def test_circle_hotspot_enter_and_exit(self):
        from backseat_app.sampling_strategies.circle_hotspot import CircleHotspotStrategy
        cfg = {'target_priorities': [TARGET], 'circle_hotspot': {
            'min_depth_limit': 10.0, 'max_depth_limit': 100.0, 'signal_threshold': 1.0,
            'thresh_high_signal_counts': 1, 'thresh_low_signal_counts': 1,
            'turn_hysteresis_m': 3.0, 'smoothing_method': 'none'}}
        s = CircleHotspotStrategy(cfg)
        events = []

        def leg(depths, count=0):
            for i, d in enumerate(depths):
                c = s.update(d, {TARGET: count if i == 2 else 0}, now=EPOCH + len(events))
                events.append(c.get('event'))
                last[0] = c
        last = [None]
        leg([20, 25, 30, 35, 40], count=5)    # descend with a detection
        leg([36, 30, 25, 20])                 # turn -> profile judged high -> CIRCLE
        self.assertEqual(last[0]['state'], 'CIRCLE')
        trig = [e for e in events if e]
        self.assertEqual(trig, ['trigger: 1 high-signal profile(s), circle band 10.0-100.0 m'])
        leg([24, 30, 35, 40])                 # quiet leg; turn -> low -> exit
        leg([36, 30])
        self.assertTrue(s.in_transit)
        self.assertIn(last[0]['state'], ('YOYO_DESCENDING', 'YOYO_ASCENDING'))
        self.assertEqual([e for e in events if e][-1], 'circle exit: hotspot lost (1 low-signal profile(s))')

# ======================================================================
# Writer thread: the caller (LCM callback thread) never does file I/O
# ======================================================================
class TestWriterThread(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.clock = Clock()
        self.gate = threading.Event()

    def make(self, gated=True, **kw):
        fake_kw = {k: kw.pop(k) for k in ('fail_write_at', 'fail_flush_at') if k in kw}
        fakes = patch_open(self, gate=self.gate if gated else None, **fake_kw)
        d = DiveCsvLog(os.path.join(self.tmp, 'logs'), clock=self.clock.wall, **kw)
        self.addCleanup(d.close)
        self.addCleanup(self.gate.set)       # runs first: never leave the writer blocked
        self.assertEqual(len(fakes), 1)
        return d, fakes[0]

    def test_row_returns_while_writer_blocked(self):
        d, fake = self.make()
        d.write_header({'strategy': 's'})
        self.assertTrue(fake.entered.wait(5.0))           # writer is blocked inside write()
        t0 = time.perf_counter()
        for i in range(200):
            d.row('event', event='e%d' % i)
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertEqual(os.path.getsize(d.path), 0)      # nothing written yet
        self.assertFalse(d.drain(0.05))                    # not drained while blocked
        self.gate.set()
        self.assertTrue(d.drain(5.0))
        meta, header, rows = read_log(d.path)
        self.assertEqual(meta['strategy'], 's')
        self.assertEqual(header, COLS_LINE)
        self.assertEqual([r['event'] for r in rows], ['e%d' % i for i in range(200)])
        self.assertNotIn(threading.get_ident(), fake.threads)
        self.assertGreaterEqual(fake.writes, 1)
        # one flush per batch, not per row
        self.assertLess(fake.flushes, 201)

    def test_queue_full_drops_and_counts(self):
        d, fake = self.make(queue_max=3)
        d.write_header({})
        self.assertTrue(fake.entered.wait(5.0))    # header taken off the queue, writer blocked
        t0 = time.perf_counter()
        caller = threading.get_ident()
        with CaptureLogs() as cap:
            for i in range(10):
                d.row('event', event='e%d' % i)
            self.assertLess(time.perf_counter() - t0, 1.0)
            self.assertEqual(d.dropped_queue_full, 7)
            self.assertEqual(cap.records, [])            # the caller never logs
            self.gate.set()
            self.assertTrue(d.drain(5.0))               # the writer reports after its batch
        self.assertEqual(len(cap.records), 1)
        self.assertIn('7 row(s) dropped', cap.records[0].getMessage())
        self.assertNotEqual(cap.records[0].thread, caller)
        self.assertEqual([r['event'] for r in read_log(d.path)[2]], ['e0', 'e1', 'e2'])

    def test_warn_queue_full_counted_apart_from_rows(self):
        d, fake = self.make(queue_max=3)
        d.write_header({})
        self.assertTrue(fake.entered.wait(5.0))    # header taken off the queue, writer blocked
        with CaptureLogs() as cap:
            for i in range(3):
                d.row('event', event='e%d' % i)       # queue now full
            self.assertEqual(d.dropped_queue_full, 0)   # guard: the rows fit
            self.assertFalse(d.warn('lost warning'))
            self.assertEqual(d.dropped_warnings, 1)
            self.assertEqual(d.dropped_queue_full, 0)   # not a row drop
            self.assertEqual(cap.records, [])
            self.gate.set()
            self.assertTrue(d.drain(5.0))
            self.assertTrue(d.warn('kept warning'))
            self.assertTrue(d.drain(5.0))
        msgs = [r.getMessage() for r in cap.records]
        self.assertEqual(msgs, ['dive log: kept warning'], msgs)   # no 'row(s) dropped' report
        self.assertEqual(d.dropped_warnings, 1)
        d.close()
        self.assertFalse(d.warn('after close'))
        self.assertEqual(d.dropped_warnings, 1)

    def test_write_error_stops_writer_no_second_header(self):
        # header = write 1, e0 = write 2, e1 = write 3 -> ENOSPC
        d, fake = self.make(gated=False, fail_write_at=3)
        with self.assertLogs('backseat_app.dive_log', level='ERROR') as logs:
            d.write_header({'strategy': 'a'})
            for i in range(10):
                d.row('event', event='e%d' % i)
            self.assertTrue(d.drain(5.0))
            d.write_header({'strategy': 'b'})          # no-op: header already queued once
            for i in range(10, 15):
                d.row('event', event='e%d' % i)
            self.assertTrue(d.drain(5.0))
        self.assertEqual(len([r for r in logs.records if r.levelname == 'ERROR']), 1)
        self.assertEqual(fake.writes, 3)                  # nothing attempted after the failure
        self.assertEqual(d.dropped_write_error, 1 + 8 + 5)   # e1 (failed) + e2..e9 + e10..e14
        text = slurp(d.path)
        self.assertEqual(text.count('# schema'), 1)
        self.assertEqual(text.splitlines().count(COLS_LINE), 1)
        self.assertNotIn('strategy: b', text)
        self.assertEqual([r['event'] for r in read_log(d.path)[2]], ['e0'])
        d.close()
        d.close()

    def test_flush_error_header_written_once(self):
        d, fake = self.make(gated=False, fail_flush_at=1)
        d.row('event', event='held')
        with self.assertLogs('backseat_app.dive_log', level='ERROR'):
            d.write_header({'strategy': 'a'})
            self.assertTrue(d.drain(5.0))
        self.assertTrue(d.header_written)
        d.write_header({'strategy': 'retry'})
        d.row('event', event='later')
        self.assertTrue(d.drain(5.0))
        d.close()
        text = slurp(d.path)
        self.assertEqual(text.count('# schema'), 1)
        self.assertEqual(text.splitlines().count(COLS_LINE), 1)
        self.assertNotIn('retry', text)
        self.assertNotIn('later', text)
        self.assertEqual(d.dropped_write_error, 1)

    def test_close_with_blocked_writer_is_bounded_and_idempotent(self):
        d, fake = self.make()
        d.write_header({})
        d.row('event', event='x')
        self.assertTrue(fake.entered.wait(5.0))
        t0 = time.perf_counter()
        with self.assertLogs('backseat_app.dive_log', level='WARNING'):
            d.close(timeout=0.3)
        elapsed = time.perf_counter() - t0
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 1.5)
        t0 = time.perf_counter()
        d.close(timeout=0.3)
        self.assertLess(time.perf_counter() - t0, 0.1)
        d.row('event', event='after close')              # ignored, no exception

    def test_row_and_header_after_close_queue_nothing(self):
        d, fake = self.make(gated=False)
        d.row('event', event='held')
        d.close()
        d.write_header({})
        d.row('event', event='late')
        d.row('event', event='later')
        self.assertEqual(d._q.unfinished_tasks, 0)
        self.assertEqual(d._q.qsize(), 0)
        self.assertTrue(d.drain(0.0))
        self.assertEqual(d.dropped_after_close, 2)
        self.assertEqual(slurp(d.path), '')
        self.assertFalse(d.header_written)

    def test_close_writes_everything_queued(self):
        d, fake = self.make(gated=False)
        d.write_header({})
        for i in range(50):
            d.row('event', event='e%d' % i)
        d.close()                                         # no drain(): close waits for the writer
        self.assertEqual(len(read_log(d.path)[2]), 50)
        self.assertTrue(fake.f.closed)
        self.assertNotIn(threading.get_ident(), fake.threads)


class TestProcessorThreading(_ProcTest):
    def test_latch_and_ticks_do_no_file_io_on_caller_thread(self):
        gate = threading.Event()
        fakes = patch_open(self, gate=gate)
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.addCleanup(gate.set)
        caller = threading.get_ident()
        t0 = time.perf_counter()
        for i in range(3):
            self.tick(p, 30.0 + i)
        p.handle_detection_list('DETECTION_LIST', det_msg([(TARGET, 0.9, (0, 0, 1, 1))]))
        p.apply_mission_config(dict(KNOBS_HOCKEY))       # latch: header + held rows queued
        self.assertTrue(p._mission_cfg_latched)          # guard
        self.assertTrue(fakes[0].entered.wait(5.0))      # writer took the header item, blocked
        for i in range(5):
            self.tick(p, 40.0 + i)
            p.handle_detection_list('DETECTION_LIST', det_msg([(TARGET, 0.8, (0, 0, 1, 1))]))
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertEqual(os.path.getsize(p._dive.path), 0)
        gate.set()
        p.close_dive_log()
        rows = read_log(p._dive)[2]
        self.assertEqual(len(by_type(rows, 'tick')), 8)
        self.assertEqual(len(by_type(rows, 'det')), 6)
        self.assertGreaterEqual(fakes[0].writes, 1)                     # guard: it wrote
        self.assertNotIn(caller, fakes[0].threads)


    def test_blocked_logging_never_blocks_the_dive_path(self):
        """Writer stalled + queue full + a logging handler that blocks: the dive
        path on the LCM thread still returns promptly; the drop and error counts
        are reported later from the writer thread."""
        file_gate, log_gate = threading.Event(), threading.Event()
        fakes = patch_open(self, gate=file_gate)
        p_max = mock.patch.object(dive_log, 'QUEUE_MAX', 3)
        p_max.start()
        self.addCleanup(p_max.stop)
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        self.addCleanup(file_gate.set)
        caller = threading.get_ident()
        with CaptureLogs(gate=log_gate) as cap:
            p.apply_mission_config(dict(KNOBS_HOCKEY))        # header item -> writer blocks
            self.assertTrue(fakes[0].entered.wait(5.0))
            t0 = time.perf_counter()
            for i in range(20):
                self.tick(p, 40.0 + i)
                p.handle_detection_list('DETECTION_LIST', det_msg([(TARGET, 0.8, (0, 0, 1, 1))]))
            with mock.patch.object(p, '_dive_dets', side_effect=RuntimeError('boom')):
                for _ in range(3):
                    p.handle_detection_list('DETECTION_LIST', det_msg([(TARGET, 0.8, (0, 0, 1, 1))]))
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 1.0)
            self.assertGreater(p._dive.dropped_queue_full, 0)           # guard: queue was full
            self.assertEqual(p._dive.caller_errors, 3)
            self.assertEqual([r for r in cap.records if r.thread == caller], [])
            log_gate.set()
            file_gate.set()
            self.assertTrue(p._dive.drain(5.0))
            p.close_dive_log()
        drops = [r for r in cap.records if 'dropped' in r.getMessage()]
        self.assertTrue(drops)
        self.assertIn('%d row(s) dropped' % p._dive.dropped_queue_full, drops[-1].getMessage())
        self.assertEqual([r for r in cap.records if r.thread == caller], [])
        self.assertTrue(any('3 error(s)' in r.getMessage() for r in cap.records),
                        [r.getMessage() for r in cap.records])


class TestPublishedColumn(_ProcTest):
    def test_published_matches_rate_limited_publish(self):
        cfg = hockey_cfg(self.tmp, 'circle')
        cfg['publish_rate_hz'] = 0.4             # publish every >= 2.5 s; ticks every 1 s
        p = self.proc(cfg)
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        sent = []
        for i in range(12):
            n = len(p.publisher.slates)
            self.tick(p, 30.0 + i, count=1 if i == 7 else 0)
            sent.append('1' if len(p.publisher.slates) > n else '0')
        self.assertIn('0', sent)                 # guard: some ticks not published
        self.assertIn('1', sent)
        meta, _, rows = read_log(p._dive)
        ticks = by_type(rows, 'tick')
        self.assertEqual([r['published'] for r in ticks], sent)
        self.assertEqual(sent, ['1', '0', '0', '1', '0', '0', '1', '0', '0', '1', '0', '0'])
        # command columns stay filled on unpublished ticks (computed values)
        self.assertTrue(all(r['speed_cmd'] != '' for r in ticks))
        # event rows (trigger) come after their tick row
        idx = [i for i, r in enumerate(rows) if r['event'].startswith('trigger')]
        self.assertEqual(len(idx), 1)
        self.assertEqual(rows[idx[0] - 1]['row_type'], 'tick')
        self.assertIn('published: 1 = commands sent to the frontseat this tick', meta['units'])
        self.assertEqual(by_type(rows, 'event')[0]['published'], '')


# ======================================================================
# git_sha: read .git directly, never a subprocess
# ======================================================================
SHA = '0123456789abcdef0123456789abcdef01234567'
SHA2 = 'fedcba9876543210fedcba9876543210fedcba98'


class TestGitSha(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        self.git = os.path.join(self.repo, '.git')
        os.makedirs(self.git)
        for name in ('run', 'Popen', 'call', 'check_output'):
            p = mock.patch.object(subprocess, name, side_effect=AssertionError('subprocess spawned'))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(os, 'system', side_effect=AssertionError('os.system'))
        p.start()
        self.addCleanup(p.stop)

    def put(self, rel, text, base=None):
        path = os.path.join(base or self.git, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)

    def test_loose_ref(self):
        self.put('HEAD', 'ref: refs/heads/main\n')
        self.put('refs/heads/main', SHA + '\n')
        self.assertEqual(dive_log.read_git_sha(self.repo), SHA[:7])

    def test_packed_ref(self):
        self.put('HEAD', 'ref: refs/heads/feature/x\n')
        self.put('packed-refs', '# pack-refs with: peeled fully-peeled sorted\n'
                 '%s refs/heads/main\n%s refs/heads/feature/x\n^%s\n' % (SHA2, SHA, SHA2))
        self.assertEqual(dive_log.read_git_sha(self.repo), SHA[:7])

    def test_detached_head(self):
        self.put('HEAD', SHA2 + '\n')
        self.assertEqual(dive_log.read_git_sha(self.repo), SHA2[:7])

    def test_worktree_gitdir_file(self):
        main_git = os.path.join(self.repo, 'main', '.git')
        wt_git = os.path.join(main_git, 'worktrees', 'wt')
        self.put('HEAD', 'ref: refs/heads/wt-branch\n', base=wt_git)
        self.put('commondir', '../..\n', base=wt_git)
        self.put('refs/heads/wt-branch', SHA + '\n', base=main_git)
        wt = os.path.join(self.repo, 'wt')
        self.put('.git', 'gitdir: %s\n' % wt_git, base=wt)
        self.assertEqual(dive_log.read_git_sha(wt), SHA[:7])

    def test_failures_are_unknown(self):
        self.assertEqual(dive_log.read_git_sha(os.path.join(self.repo, 'nope')), 'unknown')
        self.assertEqual(dive_log.read_git_sha(self.repo), 'unknown')          # no HEAD
        self.put('HEAD', 'ref: refs/heads/missing\n')
        self.assertEqual(dive_log.read_git_sha(self.repo), 'unknown')
        self.put('HEAD', 'garbage\n')
        self.assertEqual(dive_log.read_git_sha(self.repo), 'unknown')

    def test_cached_git_sha_spawns_no_subprocess(self):
        old = dive_log._GIT_SHA
        self.addCleanup(setattr, dive_log, '_GIT_SHA', old)
        dive_log._GIT_SHA = None
        sha = dive_log.git_sha()
        self.assertRegex(sha, r'^([0-9a-f]{7}|unknown)$')
        self.assertFalse(subprocess.run.called or subprocess.Popen.called)



class TestGitShaRealRepo(unittest.TestCase):
    def test_real_repo_matches_git(self):
        r = subprocess.run(['git', '-C', _repo, 'rev-parse', 'HEAD'], stdout=subprocess.PIPE,
                           universal_newlines=True, timeout=10)
        if r.returncode != 0:
            self.skipTest('not a git checkout')
        self.assertEqual(dive_log.read_git_sha(_repo), r.stdout.strip()[:7])


# ======================================================================
# Integration: processor -> CSV -> plot tool / pandas
# ======================================================================
class TestIntegrationPlot(_ProcTest):
    def test_processor_csv_plots_and_reads(self):
        p = self.proc(hockey_cfg(self.tmp, 'circle'))
        p.lat, p.lon = 36.8, -121.9
        p.apply_mission_config(dict(KNOBS_HOCKEY))
        depth, step = 25.0, 1.0
        for i in range(120):
            depth += step
            if depth >= 95 or depth <= 22:
                step = -step
            p.lat += 1e-5
            p.lon += 1e-5
            n = 1 if i in (40, 41) else 0
            self.tick(p, depth, count=n)
            p.current_depth = depth
            if n:
                p.handle_detection_list('DETECTION_LIST', det_msg(
                    [(TARGET, 0.8, (0.1, 0.1, 0.2, 0.2)), ('fish', 0.9, (0, 0, 1, 1))], seq=i))
        p.close_dive_log()
        path = p._dive.path
        env = dict(os.environ, MPLBACKEND='Agg')
        r = subprocess.run([sys.executable, PLOT, path], env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        png = path[:-4] + '.png'
        self.assertGreater(os.path.getsize(png), 1000)
        self.assertNotIn('malformed', r.stderr)
        import pandas as pd
        df = pd.read_csv(path, comment='#')
        self.assertEqual(list(df.columns), COLS)
        self.assertEqual(set(df['row_type']), {'tick', 'det', 'event'})
        self.assertEqual((df['row_type'] == 'tick').sum(), 120)
        self.assertEqual(sorted(df.loc[df.row_type == 'det', 'class'].unique()), [TARGET])
        self.assertEqual(df.loc[df.row_type == 'tick', 'counts'].dropna().tolist(),
                         [TARGET + ':1', TARGET + ':1'])
        self.assertTrue(df.loc[df.row_type == 'event', 'event'].str.startswith('trigger').any())


if __name__ == '__main__':
    unittest.main()
