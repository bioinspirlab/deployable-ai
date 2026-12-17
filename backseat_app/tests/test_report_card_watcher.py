"""Tests for backseat_app/report_card_watcher.py (fake clock, growing CSV, fake renderer)."""
import ast
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from backseat_app import report_card_watcher as rw
from report_card_synth import DiveBuilder, const, run_segment

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


class Clock(object):
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def _no_live_probe(monkeypatch):
    """startup() watches the link target for growth for LIVE_PROBE_S; tests that
    need it set it themselves."""
    monkeypatch.setattr(rw, 'LIVE_PROBE_S', 0.0)


class FakeRender(object):
    def __init__(self, result=True, exc=None):
        self.calls = []          # (csv path, status)
        self.latest = []         # latest mode of each call
        self.last_error = ''
        self.result = result
        self.exc = exc

    def __call__(self, path, status='in-progress', timeout=None, latest='auto'):
        self.calls.append((path, status))
        self.latest.append(latest)
        if self.exc is not None:
            raise self.exc
        return self.result


class Dive(object):
    """A dive CSV that grows: append rows from a DiveBuilder."""

    def __init__(self, path, strategy='hockey_stop'):
        self.path = str(path)
        self.b = DiveBuilder(strategy)
        with open(self.path, 'w') as f:
            f.write(self.b.header_text())
        self.n = 0
        self.t = self.b.t0

    def flush(self, tail=''):
        with open(self.path, 'a') as f:
            f.write(''.join(self.b.rows[self.n:]) + tail)
        self.n = len(self.b.rows)

    def seg(self, dur, state, depth, event=None, counts=None):
        self.t = run_segment(self.b, self.t, dur, state, const(depth),
                             (lambda ti: counts) if counts else None, event=event)
        self.flush()


def make(tmp_path, render=None, clock=None, **cfg):
    link = tmp_path / 'dive.csv'
    conf = dict(rw.DEFAULTS)
    conf.update(cfg)
    clock = clock or Clock()
    render = render or FakeRender()
    w = rw.Watcher(link=str(link), out_dir=str(tmp_path / 'cards'), render=render,
                   clock=clock, interval_s=conf['interval_s'],
                   surface_depth_m=conf['surface_depth_m'], timeout_s=conf['timeout_s'])
    return w, render, clock, link


def point(link, target):
    tmp = str(link) + '.tmp'
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(os.path.relpath(str(target), os.path.dirname(str(link))), tmp)
    os.replace(tmp, str(link))


def reasons(w):
    return [r for _, r in w.render_log]


# ------------------------------------------------------------------ decisions
def test_no_file_no_render(tmp_path):
    w, r, clock, link = make(tmp_path)
    for _ in range(5):
        w.poll()
        clock.t += 700
    assert r.calls == []


def test_startup_render_then_interval_only_if_grown(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    assert r.calls == [(os.path.realpath(d.path), 'in-progress')]   # startup render
    # The file grows, but the interval has not passed: no render.
    clock.t += 300
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    assert len(r.calls) == 1
    # Interval passed and the file grew: one render.
    clock.t += 310
    w.poll()
    assert len(r.calls) == 2
    assert reasons(w)[-1] == 'interval'
    # Interval passed again, but no growth: no render.
    for _ in range(5):
        clock.t += 700
        w.poll()
    assert len(r.calls) == 2


def test_startup_skips_when_card_is_up_to_date(tmp_path):
    from backseat_app import report_card as rc
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    rc.write_outputs(d.path, str(tmp_path / 'cards'))    # made from these bytes
    old = time.time() - 3600                             # its mtime does not matter
    os.utime(str(tmp_path / 'cards' / 'dive_a.txt'), (old, old))
    w.poll()
    assert r.calls == []
    clock.t += 700
    w.poll()
    assert r.calls == []          # no growth since startup either


def test_surfacing_debounce(tmp_path):
    w, r, clock, link = make(tmp_path, surface_depth_m=2.0)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    n0 = len(r.calls)
    clock.t += 100                      # past the minimum gap after the startup render
    # 20 s at the surface: not yet 30 s.
    d.seg(20, 'TRANSECT', 0.5)
    clock.t += 10
    w.poll()
    assert len(r.calls) == n0
    # Over 30 s at the surface: one render.
    d.seg(20, 'TRANSECT', 0.5)
    clock.t += 10
    w.poll()
    assert len(r.calls) == n0 + 1
    assert reasons(w)[-1] == 'surfacing'
    # Hover at the surface (and bob to 3 m) for a long time: no more surfacing renders.
    for _ in range(10):
        d.seg(30, 'TRANSECT', 0.5)
        d.seg(10, 'TRANSECT', 3.0)
        clock.t += 10
        w.poll()
    assert reasons(w).count('surfacing') == 1
    # Dive below 10 m and come back up: a second surfacing.
    d.seg(60, 'TRANSECT', 30.0)
    w.poll()
    d.seg(40, 'TRANSECT', 1.0)
    clock.t += 10
    w.poll()
    assert reasons(w).count('surfacing') == 2


def test_shallow_dive_is_not_a_surfacing(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 8.0)          # never deeper than 10 m
    d.seg(60, 'TRANSECT', 0.5)
    w.poll()
    clock.t += 10
    d.seg(60, 'TRANSECT', 0.5)
    w.poll()
    assert 'surfacing' not in reasons(w)
    assert len(r.calls) == 1            # the startup render only


def test_render_60s_after_episode_end(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    n0 = len(r.calls)
    d.seg(20, 'HOCKEY_STOP', 40.0, event='trigger: 3 counts in 60 s >= 3 at 40.0 m')
    clock.t += 10
    w.poll()
    d.seg(100, 'STOP_HOLD', 40.0, event='stop: brake done, hold at 40.0 m')
    clock.t += 10
    w.poll()
    assert len(r.calls) == n0           # still in the episode
    d.seg(10, 'TRANSECT', 40.0, event='stop: hold done, resume transect')
    clock.t += 10
    w.poll()                            # end seen here
    assert len(r.calls) == n0
    clock.t += 50
    d.seg(10, 'TRANSECT', 40.0)
    w.poll()
    assert len(r.calls) == n0           # 50 s after the end
    clock.t += 11
    w.poll()
    assert len(r.calls) == n0 + 1       # 61 s after the end
    assert reasons(w)[-1] == 'episode end'
    clock.t += 100
    w.poll()
    assert len(r.calls) == n0 + 1       # only once


def test_circle_hotspot_episode_end(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv', strategy='circle_hotspot')
    point(link, d.path)
    d.seg(60, 'YOYO_DESCENDING', 40.0)
    d.seg(60, 'YOYO_ASCENDING', 30.0)
    w.poll()
    d.seg(60, 'CIRCLE', 40.0, event='trigger: 2 high-signal profile(s), circle band 1-2 m')
    d.seg(60, 'YOYO_DESCENDING', 40.0, event='circle exit: hotspot lost (2 low-signal profile(s))')
    clock.t += 10
    w.poll()
    clock.t += 61
    w.poll()
    assert reasons(w)[-1] == 'episode end'


def test_link_switch_to_new_file(tmp_path):
    w, r, clock, link = make(tmp_path)
    a = Dive(tmp_path / 'dive_a.csv')
    point(link, a.path)
    a.seg(60, 'TRANSECT', 40.0)
    w.poll()
    clock.t += 100
    a.seg(60, 'TRANSECT', 40.0)             # unrendered growth in the old file
    b = Dive(tmp_path / 'dive_b.csv')
    point(link, b.path)                     # backseat restart
    w.poll()
    # The old file gets its last (FINAL) card.
    assert r.calls[-1] == (os.path.realpath(a.path), 'final')
    assert w.current == os.path.realpath(b.path)
    # The new file is tracked from its start: its rows drive the decisions.
    b.seg(60, 'TRANSECT', 40.0)
    clock.t += 700
    w.poll()
    assert r.calls[-1] == (os.path.realpath(b.path), 'in-progress')
    # Surfacing in the new file is seen.
    b.seg(40, 'TRANSECT', 0.5)
    clock.t += rw.MIN_GAP_S
    w.poll()
    assert reasons(w)[-1] == 'surfacing'
    assert r.calls[-1][0] == os.path.realpath(b.path)


def test_partial_last_line_ignored(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    # The writer has written half of a tick row that would mean "at the surface".
    t = d.t
    d.b.tick(t, 0.5, 'TRANSECT')
    line = d.b.rows.pop()
    cut = line.index('0.50') + 1           # '...,0' : would parse as depth 0
    with open(d.path, 'a') as f:
        f.write(line[:cut])
    w.poll()
    assert w.last_depth == pytest.approx(40.0)
    offset = w.offset
    # The rest of the line arrives: it is read whole, once.
    with open(d.path, 'a') as f:
        f.write(line[cut:])
    w.poll()
    assert w.last_depth == pytest.approx(0.5)
    assert w.offset == offset + len(line)


def test_truncated_file_restarts(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    with open(d.path, 'w') as f:
        f.write(d.b.header_text())
    w.poll()                                # smaller than the offset: start again
    assert w.offset == len(d.b.header_text())


def test_render_crash_does_not_stop_loop(tmp_path):
    render = FakeRender(exc=RuntimeError('boom'))
    w, r, clock, link = make(tmp_path, render=render)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()                                 # must not raise
    clock.t += 700
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    assert len(render.calls) == 2


def test_min_gap_between_renders(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    d.seg(40, 'TRANSECT', 0.5)              # surfacing right after the startup render
    clock.t += 5
    w.poll()
    assert len(r.calls) == 1                # held back by the minimum gap
    clock.t += rw.MIN_GAP_S
    w.poll()
    assert reasons(w)[-1] == 'surfacing'


# ------------------------------------------------------------------ subprocess renderer
def _renderer(tmp_path, code, timeout):
    script = tmp_path / 'fake_render.py'
    script.write_text(textwrap.dedent(code))
    return rw.SubprocessRenderer(str(tmp_path / 'cards'), timeout_s=timeout,
                                 cmd=[sys.executable, str(script)])


def test_subprocess_renderer_ok(tmp_path):
    r = _renderer(tmp_path, """
        import sys, os
        open(os.path.join(sys.argv[sys.argv.index('-o') + 1], 'ok'), 'w').write(' '.join(sys.argv[1:]))
    """, 10)
    os.makedirs(str(tmp_path / 'cards'))
    assert r('/x/dive.csv', status='final', latest='deep') is True
    assert (tmp_path / 'cards' / 'ok').read_text().endswith('--status final --latest deep')


def test_subprocess_renderer_crash(tmp_path):
    r = _renderer(tmp_path, """
        import sys
        sys.stderr.write('Traceback (most recent call last):\\n  ...\\nValueError: boom happened\\n')
        sys.exit(3)
    """, 10)
    assert r('/x/dive.csv') is False
    assert 'exit 3' in r.last_error
    assert 'ValueError: boom happened' in r.last_error


def test_failed_render_logged_with_reason(tmp_path, caplog):
    render = FakeRender(result=False)
    render.last_error = 'exit 3: ValueError: boom happened'
    w, r, clock, link = make(tmp_path, render=render)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    with caplog.at_level('ERROR', logger='report_card'):
        w.poll()
    msgs = [rec.getMessage() for rec in caplog.records if rec.levelname == 'ERROR']
    assert any('startup' in m and 'exit 3' in m and 'boom happened' in m for m in msgs), msgs


def test_log_format_has_time():
    assert '%(asctime)s' in rw.LOG_FORMAT


def test_subprocess_renderer_hang_killed(tmp_path):
    r = _renderer(tmp_path, """
        import os, time
        open(os.environ['PIDFILE'], 'w').write(str(os.getpid()))
        time.sleep(600)
    """, 1.0)
    pidfile = tmp_path / 'pid'
    os.environ['PIDFILE'] = str(pidfile)
    try:
        t0 = time.time()
        assert r('/x/dive.csv') is False
        dt = time.time() - t0
    finally:
        del os.environ['PIDFILE']
    assert dt < 10
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_hanging_render_does_not_stop_loop(tmp_path):
    r = _renderer(tmp_path, "import time; time.sleep(600)", 0.5)
    w, _, clock, link = make(tmp_path, render=r)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    clock.t += 700
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    assert reasons(w) == ['startup', 'interval']
    assert [ok for ok, _ in w.render_results] == [False, False]


def test_stop_request_kills_running_render(tmp_path):
    stop = threading.Event()
    r = _renderer(tmp_path, "import time; time.sleep(600)", 100)
    r.should_stop = stop.is_set
    threading.Timer(0.5, stop.set).start()
    t0 = time.time()
    assert r('/x/dive.csv') is False
    assert time.time() - t0 < 10


# ------------------------------------------------------------------ SIGTERM / main
def test_run_stops_with_one_final_render(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    w.run(stop, poll_s=0.05)
    # The CSV does not grow: startup() finishes it, and the stop adds one FINAL.
    # (FakeRender writes no card, so the card is never fresh.)
    assert r.calls[0] == (os.path.realpath(d.path), 'final-restart')
    assert r.calls[-1] == (os.path.realpath(d.path), 'final')
    assert sum(1 for _, st in r.calls if st == 'final') == 1


def test_sigterm_process_writes_final_card(tmp_path):
    """The real service process: SIGTERM -> one --final render -> exit 0."""
    d = Dive(tmp_path / 'dive_a.csv')
    d.seg(120, 'TRANSECT', 40.0)
    link = tmp_path / 'dive.csv'
    point(link, d.path)
    cards = tmp_path / 'cards'
    cfg = tmp_path / 'cfg.yaml'
    cfg.write_text("dive_log: {link: '%s', dir: '%s'}\nreport_card: {enabled: true, dir: '%s', "
                   "interval_s: 600, surface_depth_m: 2.0, timeout_s: 60}\n"
                   % (link, tmp_path, cards))
    writing = threading.Event()
    writing.set()

    def backseat():                             # the backseat writes a row every 0.2 s
        while writing.is_set():
            d.seg(1, 'TRANSECT', 40.0)
            time.sleep(0.2)
    th = threading.Thread(target=backseat)
    th.start()
    p = subprocess.Popen([sys.executable, '-m', 'backseat_app.report_card_watcher',
                          '-c', str(cfg), '--poll-s', '0.2'], cwd=REPO,
                         env=dict(os.environ, MPLBACKEND='Agg'),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not (cards / 'latest.txt').exists():
            time.sleep(0.2)
        assert (cards / 'latest.txt').exists(), 'startup card never written'
        assert 'IN PROGRESS' in (cards / 'latest.txt').read_text()   # live: not finalized
        writing.clear()
        th.join()
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=60)
    finally:
        writing.clear()
        th.join()
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0, out
    assert (cards / 'latest.txt').read_text().splitlines()[0].endswith('- FINAL'), out
    assert (cards / 'dive_a.txt').read_text().splitlines()[0].endswith('- FINAL')
    assert '%(asctime)' not in out and 'render done (stop)' in out


def test_disabled_idles_and_exits_on_sigterm(tmp_path):
    cfg = tmp_path / 'cfg.yaml'
    cfg.write_text("report_card: {enabled: false, dir: '%s'}\n" % (tmp_path / 'cards'))
    p = subprocess.Popen([sys.executable, '-m', 'backseat_app.report_card_watcher',
                          '-c', str(cfg), '--poll-s', '0.2'], cwd=REPO,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(1.5)
        assert p.poll() is None, 'disabled watcher exited (systemd would restart it in a loop)'
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0, out
    assert 'disabled' in out.lower()


# ------------------------------------------------------------------ config
def test_config_defaults_on_bad_file(tmp_path):
    for text in ('', ': : not yaml [', 'report_card: 7\n', 'report_card: {interval_s: -5, '
                 'timeout_s: abc, surface_depth_m: null, dir: 3}\n', '- a list\n'):
        p = tmp_path / 'c.yaml'
        p.write_text(text)
        cfg = rw.load_config(str(p))
        assert cfg['interval_s'] == rw.DEFAULTS['interval_s'], text
        assert cfg['timeout_s'] == rw.DEFAULTS['timeout_s'], text
        assert cfg['surface_depth_m'] == rw.DEFAULTS['surface_depth_m'], text
        assert cfg['enabled'] is True, text
        assert cfg['dir'] == os.path.join(rw.REPO_ROOT, 'report_card'), text
        assert cfg['link'] == os.path.join(rw.REPO_ROOT, 'dive.csv'), text
        assert cfg['dive_dir'] == os.path.join(rw.REPO_ROOT, 'dive_logs'), text
    cfg = rw.load_config(str(tmp_path / 'missing.yaml'))
    assert cfg['interval_s'] == rw.DEFAULTS['interval_s']


def test_config_values_and_defaults_match_dive_log(tmp_path):
    p = tmp_path / 'c.yaml'
    p.write_text("dive_log: {link: '/x/dive.csv'}\nreport_card: {enabled: false, "
                 "dir: '/y', interval_s: 300, surface_depth_m: 3, timeout_s: 90}\n")
    cfg = rw.load_config(str(p))
    assert cfg == dict(enabled=False, dir='/y', interval_s=300.0, surface_depth_m=3.0,
                       timeout_s=90.0, link='/x/dive.csv',
                       dive_dir=os.path.join(rw.REPO_ROOT, 'dive_logs'))
    p.write_text("dive_log: {dir: '/z/logs'}\n")
    assert rw.load_config(str(p))['dive_dir'] == '/z/logs'
    # The '' default for the link is the same as the backseat's (dive_log.resolve_paths).
    from backseat_app import dive_log
    real_root = os.path.abspath(os.path.join(os.path.dirname(dive_log.__file__), '..'))
    assert rw.REPO_ROOT == real_root
    p.write_text("dive_log: {link: ''}\n")
    old = dive_log.REPO_ROOT
    dive_log.REPO_ROOT = real_root           # conftest points it at a temp dir
    try:
        assert rw.load_config(str(p))['link'] == dive_log.resolve_paths({})[1]
    finally:
        dive_log.REPO_ROOT = old


def test_repo_config_has_report_card_block():
    import yaml
    for name in ('app_cfg.yaml', 'app_cfg_sim.yaml'):
        with open(os.path.join(REPO, 'backseat_app', 'config', name)) as f:
            block = yaml.safe_load(f)['report_card']
        assert set(block) == {'enabled', 'dir', 'interval_s', 'surface_depth_m', 'timeout_s'}, name
        assert isinstance(block['enabled'], bool), name
        assert isinstance(block['dir'], str), name
        for key in ('interval_s', 'surface_depth_m', 'timeout_s'):
            assert rw._positive(block[key]), (name, key)


def test_search_states_match_report_card():
    from backseat_app import report_card as rc
    assert rw.SEARCH_STATES == rc.SEARCH_STATES
    assert rw.STATUS_LABELS == dict(rc.STATUS_LABELS)
    assert rw.DEEP_M == rc.DEEP_M and rw.SURFACE_HOLD_S == rc.SURFACE_HOLD_S


# ------------------------------------------------------------------ isolation
FORBIDDEN = ('lcm', 'lrauv', 'backseat_app.processing', 'backseat_app.main',
             'backseat_app.dive_log', 'backseat_app.sampling_strategies',
             'backseat_app.detection', 'backseat_app.platform', 'backseat_app.virtual_sensor',
             'mwt', 'exlcm', 'lcm_types')
ALLOWED_TOP = {
    'report_card_watcher.py': {'argparse', 'csv', 'logging', 'os', 'signal', 'subprocess',
                               'sys', 'threading', 'time', 'yaml', 'math', 'errno', 'glob',
                               'tempfile', 're'},
    'report_card.py': {'argparse', 'csv', 'io', 'logging', 'math', 'os', 'sys', 'tempfile',
                       'time', 'datetime', 'numpy', 'matplotlib', 'collections', 'glob',
                       'PIL', 're', 'array'},
}


def _imports(path):
    tree = ast.parse(open(path).read())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            out.append(('.' * node.level) + mod)
            out += ['%s%s.%s' % ('.' * node.level, mod, a.name) for a in node.names]
    return out


@pytest.mark.parametrize('name', sorted(ALLOWED_TOP))
def test_static_imports(name):
    mods = _imports(os.path.join(REPO, 'backseat_app', name))
    assert len(mods) >= 5, 'found almost no imports: the parser would pass vacuously'
    for m in mods:
        assert not m.startswith('.'), (name, m)        # no relative imports into the app
        assert not any(m == f or m.startswith(f + '.') for f in FORBIDDEN), (name, m)
        assert m.split('.')[0] in ALLOWED_TOP[name], (name, m)


def test_package_init_imports_nothing():
    """`python -m backseat_app.<x>` runs backseat_app/__init__.py first."""
    assert _imports(os.path.join(REPO, 'backseat_app', '__init__.py')) == []


def test_runtime_imports_isolated():
    code = ("import sys, backseat_app.report_card_watcher, backseat_app.report_card\n"
            "assert 'backseat_app.report_card_watcher' in sys.modules\n"
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('lcm', 'lrauv', 'mwt', 'exlcm')"
            " or m in ('backseat_app.processing', 'backseat_app.main', 'backseat_app.dive_log'))\n"
            "print(bad)\n")
    r = subprocess.run([sys.executable, '-c', code], cwd=REPO, capture_output=True, text=True,
                       timeout=120, env=dict(os.environ, MPLBACKEND='Agg'))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == '[]'


def test_watcher_does_not_import_matplotlib():
    """The long-running process stays small: matplotlib loads only in the child."""
    code = "import sys, backseat_app.report_card_watcher; print('matplotlib' in sys.modules)"
    r = subprocess.run([sys.executable, '-c', code], cwd=REPO, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == 'False'


# ------------------------------------------------------------------ unit file
def test_unit_file():
    text = open(os.path.join(REPO, 'scripts', 'report_card.service')).read()
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith('#')]
    for want in ('User=dsbi', 'WorkingDirectory=/home/dsbi/software/triton-deployable-ai',
                 'Restart=always', 'RestartSec=10', 'Nice=19', 'CPUQuota=50%',
                 'MemoryMax=512M', 'TimeoutStopSec=30', 'MemoryHigh=384M',
                 'OOMScoreAdjust=1000', 'IOSchedulingClass=idle',
                 'WantedBy=multi-user.target', 'Environment=MPLBACKEND=Agg', 'KillMode=mixed'):
        assert want in lines, want
    exec_line = [l for l in lines if l.startswith('ExecStart=')]
    assert exec_line == ['ExecStart=/home/dsbi/software/triton-deployable-ai/.venv/bin/python '
                         '-m backseat_app.report_card_watcher']
    # No ordering or dependency on the backseat in either direction: a stop of one
    # must never delay a start of the other.
    for dep in ('Requires=', 'BindsTo=', 'PartOf=', 'Wants=', 'Requisite=', 'Before=',
                'After=', 'Conflicts=', 'Upholds=', 'PropagatesStopTo='):
        assert not any(l.startswith(dep) and 'backseat' in l for l in lines), dep
    backseat = open(os.path.join(REPO, 'scripts', 'backseat_app.service')).read()
    assert 'report_card' not in backseat


# ------------------------------------------------------------------ fix round
def inproc(out_dir):
    """The real renderer, in this process (fast, deterministic)."""
    from backseat_app import report_card as rc

    def render(path, status='in-progress', timeout=None, latest='auto'):
        render.calls.append((path, status))
        render.latest.append(latest)
        rc.write_outputs(path, out_dir, status=status, latest=latest)
        return True
    render.calls = []
    render.latest = []
    render.last_error = ''
    return render


def make_full(tmp_path, render, clock=None):
    logs = tmp_path / 'dive_logs'
    logs.mkdir(exist_ok=True)
    link = tmp_path / 'dive.csv'
    clock = clock or Clock()
    w = rw.Watcher(link=str(link), out_dir=str(tmp_path / 'cards'), render=render, clock=clock,
                   dive_dir=str(logs))
    return w, clock, None, logs, link


def card(tmp_path, name):
    return (tmp_path / 'cards' / name).read_text()


def test_replay_mission_restart_surface_session(tmp_path):
    """Steps 2-5: the mission CSV, the backseat dies without a FINAL card, the
    Jetson boots at the surface, and a surface-session CSV starts 30 s later."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w1, clock, wall, logs, link = make_full(tmp_path, render)
    w1.startup()                               # the Jetson boots: no dive CSV yet
    assert render.calls == []
    # 2. The backseat starts during the dive: a new mission CSV.
    a = Dive(logs / 'dive_20261110T221500Z.csv')
    point(link, a.path)
    a.seg(60, 'TRANSECT', 20.0)
    a.seg(240, 'TRANSECT', 40.0)
    w1.poll()
    assert render.calls[-1][1] == 'in-progress'
    # 3. Triggers and a surfacing for comms.
    a.seg(20, 'HOCKEY_STOP', 40.0, event='trigger: 3 counts in 60 s >= 3 at 40.0 m')
    a.seg(100, 'STOP_HOLD', 40.0, event='stop: brake done, hold at 40.0 m')
    a.seg(100, 'TRANSECT', 40.0, event='stop: hold done, resume transect')
    clock.t += 700
    w1.poll()
    a.seg(60, 'TRANSECT', 0.5)
    clock.t += 700
    w1.poll()
    a.seg(200, 'TRANSECT', 40.0)
    # 4. A last trigger and the ascent, after the last card; then the power goes off
    #    (no SIGTERM, no FINAL card).
    a.seg(20, 'HOCKEY_STOP', 40.0, event='trigger: 3 counts in 60 s >= 3 at 40.0 m')
    a.seg(100, 'STOP_HOLD', 40.0, event='stop: brake done, hold at 40.0 m')
    a.seg(60, 'TRANSECT', 5.0, event='stop: hold done, resume transect')
    assert 'Triggers: 1' in card(tmp_path, 'latest.txt')
    del w1
    # 5. Reboot at the surface.
    render.calls[:] = []
    w2 = rw.Watcher(link=str(link), out_dir=cards, render=render, clock=Clock(5000.0),
                    dive_dir=str(logs))
    w2.startup()
    assert render.calls == [(os.path.realpath(a.path), 'final-restart')]
    latest = card(tmp_path, 'latest.txt')
    assert 'FINAL (completed after restart)' in latest
    assert 'dive_20261110T221500Z.csv' in latest
    assert 'Triggers: 2' in latest                 # the rows after the last card
    w2.poll()                                     # link still on the mission CSV
    assert len(render.calls) == 1                 # its card is up to date
    # ~30 s later backseat_app starts: a surface-session CSV, the link moves.
    b = Dive(logs / 'dive_20261111T030000Z.csv')
    point(link, b.path)
    b.seg(60, 'TRANSECT', 0.4)
    w2.clock.t += 10
    w2.poll()
    w2.clock.t += 700
    b.seg(60, 'TRANSECT', 0.4)
    w2.poll()
    a_renders = [c for c in render.calls if c[0] == os.path.realpath(a.path)]
    assert a_renders == [(os.path.realpath(a.path), 'final-restart')]
    assert any(c[0] == os.path.realpath(b.path) for c in render.calls)
    assert 'IN PROGRESS' in card(tmp_path, 'dive_20261111T030000Z.txt')
    assert card(tmp_path, 'latest.txt') == latest
    assert (tmp_path / 'cards' / 'latest.png').read_bytes() == \
        (tmp_path / 'cards' / 'dive_20261110T221500Z.png').read_bytes()
    # The operator ends the surface session: the session card is FINAL, latest.* unchanged.
    w2.finish()
    assert 'FINAL' in card(tmp_path, 'dive_20261111T030000Z.txt')
    assert card(tmp_path, 'latest.txt') == latest


def test_new_deep_csv_takes_over_latest(tmp_path):
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, wall, logs, link = make_full(tmp_path, render)
    a = Dive(logs / 'dive_20261110T221500Z.csv')
    point(link, a.path)
    a.seg(120, 'TRANSECT', 40.0)
    w.poll()
    b = Dive(logs / 'dive_20261111T030000Z.csv')
    point(link, b.path)
    b.seg(120, 'TRANSECT', 5.0)                  # still shallow
    clock.t += 700
    w.poll()
    clock.t += 700
    b.seg(10, 'TRANSECT', 5.0)
    w.poll()
    assert 'dive_20261110T221500Z.csv' in card(tmp_path, 'latest.txt')
    b.seg(60, 'TRANSECT', 30.0)                  # now deeper than 10 m
    clock.t += 700
    w.poll()
    assert 'dive_20261111T030000Z.csv' in card(tmp_path, 'latest.txt')


def _write_csv(path, depth=40.0, secs=120):
    b = DiveBuilder('hockey_stop')
    run_segment(b, b.t0, secs, 'TRANSECT', const(depth))
    b.write(path)
    return str(path)


def test_startup_finalizes_newest_three_oldest_first(tmp_path):
    render = FakeRender()
    w, clock, wall, logs, link = make_full(tmp_path, render)
    paths = [_write_csv(logs / ('dive_2026111%dT000000Z.csv' % i)) for i in range(5)]
    point(link, paths[-1])
    w.startup()
    assert render.calls == [(os.path.realpath(p), 'final-restart') for p in paths[2:]]


def test_startup_skips_final_cards_and_live_csv(tmp_path, monkeypatch):
    from backseat_app import report_card as rc
    monkeypatch.setattr(rw, 'LIVE_PROBE_S', 1.0)
    monkeypatch.setattr(rw, 'LIVE_PROBE_STEP_S', 0.2)
    cards = str(tmp_path / 'cards')
    render = FakeRender()
    w, clock, wall, logs, link = make_full(tmp_path, render)
    done = _write_csv(logs / 'dive_20261110T000000Z.csv')
    stale = _write_csv(logs / 'dive_20261111T000000Z.csv')
    live = Dive(logs / 'dive_20261112T000000Z.csv')
    live.seg(30, 'TRANSECT', 40.0)
    rc.write_outputs(done, cards, status='final')
    rc.write_outputs(stale, cards, status='final')
    with open(stale, 'a') as f:                 # it grew after its card: not fresh
        f.write(open(stale).read().splitlines()[-1] + '\n')
    for p in (done, stale):                     # mtimes do not matter (clock-free)
        os.utime(p, (time.time() + 3600,) * 2)
    point(link, live.path)
    stop = threading.Event()

    def writer():                               # the backseat writes 1 row a 0.1 s
        while not stop.is_set():
            live.seg(1, 'TRANSECT', 40.0)
            time.sleep(0.1)
    th = threading.Thread(target=writer)
    th.start()
    try:
        w.startup()
    finally:
        stop.set()
        th.join()
    assert render.calls == [(os.path.realpath(stale), 'final-restart')]


def test_startup_rebuilds_latest_from_newest_deep(tmp_path):
    from backseat_app import report_card as rc
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, wall, logs, link = make_full(tmp_path, render)
    deep = _write_csv(logs / 'dive_20261110T000000Z.csv', depth=40.0)
    shallow = _write_csv(logs / 'dive_20261111T000000Z.csv', depth=0.5)
    rc.write_outputs(deep, cards, status='final')
    rc.write_outputs(shallow, cards, status='final')
    for n in ('latest.png', 'latest.txt'):
        os.remove(os.path.join(cards, n))
    point(link, shallow)
    w.startup()
    assert 'dive_20261110T000000Z.csv' in card(tmp_path, 'latest.txt')
    assert card(tmp_path, 'latest.txt').splitlines()[0].endswith('- FINAL')   # status kept


def test_link_switch_finalizes_old_card_without_growth(tmp_path):
    """After a reboot the old CSV has an IN PROGRESS card and does not grow in
    this session; the link switch must still make its card FINAL."""
    from backseat_app import report_card as rc
    cards = str(tmp_path / 'cards')
    render = FakeRender()
    w, clock, wall, logs, link = make_full(tmp_path, render)
    a = _write_csv(logs / 'dive_20261110T000000Z.csv')
    rc.write_outputs(a, cards, status='in-progress')
    point(link, a)
    w.poll()                                    # its card is up to date: no render
    assert render.calls == []
    b = Dive(logs / 'dive_20261111T000000Z.csv')
    point(link, b.path)
    w.poll()
    assert render.calls == [(os.path.realpath(a), 'final')]


def test_link_switch_skips_old_final_card(tmp_path):
    from backseat_app import report_card as rc
    cards = str(tmp_path / 'cards')
    render = FakeRender()
    w, clock, wall, logs, link = make_full(tmp_path, render)
    a = Dive(logs / 'dive_20261110T000000Z.csv')
    point(link, a.path)
    a.seg(60, 'TRANSECT', 40.0)
    w.poll()
    a.seg(60, 'TRANSECT', 40.0)                 # grew after its last card ...
    rc.write_outputs(a.path, cards, status='final')   # ... but a FINAL card exists
    b = Dive(logs / 'dive_20261111T000000Z.csv')
    point(link, b.path)
    w.poll()
    assert [c for c in render.calls if c[1] != 'in-progress'] == []


def test_finish_waits_for_csv_to_settle(tmp_path, monkeypatch):
    monkeypatch.setattr(rw, 'SETTLE_STEP_S', 0.3)
    sizes = []

    class SizeRender(FakeRender):
        def __call__(self, path, status='in-progress', timeout=None, latest='auto'):
            sizes.append(os.path.getsize(path))
            return FakeRender.__call__(self, path, status, timeout, latest)
    w, r, clock, link = make(tmp_path, render=SizeRender())
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    size0 = os.path.getsize(d.path)
    writer = threading.Timer(0.15, lambda: d.seg(5, 'TRANSECT', 40.0))
    writer.start()
    w.finish()
    writer.join()
    assert os.path.getsize(d.path) > size0, 'the late rows were never written'
    assert r.calls[-1][1] == 'final'
    assert sizes[-1] == os.path.getsize(d.path)  # the last rows are in the FINAL card


def test_stop_budget_bounds_a_running_final_render(tmp_path):
    r = _renderer(tmp_path, "import time; time.sleep(600)", 100)
    stop = rw.Stop(budget_s=0.5)
    r.should_stop, r.stop_remaining = stop.is_set, stop.remaining
    stop.set()
    t0 = time.time()
    assert r('/x/dive.csv', status='final') is False
    assert time.time() - t0 < 5


def test_finish_skips_render_when_budget_is_spent(tmp_path):
    w, r, clock, link = make(tmp_path)
    d = Dive(tmp_path / 'dive_a.csv')
    point(link, d.path)
    d.seg(60, 'TRANSECT', 40.0)
    w.poll()
    stop = rw.Stop(budget_s=1.0)
    stop.set()
    w.finish(stop)
    assert [c for c in r.calls if c[1] != 'in-progress'] == []
    stop = rw.Stop(budget_s=25.0)
    stop.set()
    w.finish(stop)
    assert r.calls[-1][1] == 'final'


def test_run_calls_startup_first(tmp_path):
    render = FakeRender()
    w, clock, wall, logs, link = make_full(tmp_path, render)
    old_csv = _write_csv(logs / 'dive_20261110T000000Z.csv')
    point(link, old_csv)
    stop = threading.Event()
    stop.set()                                  # stop at once: startup still runs first
    w.run(stop, poll_s=0.01)
    assert render.calls[0] == (os.path.realpath(old_csv), 'final-restart')


# ------------------------------------------------------------------ round 3: no clock dependence
def _final_card(path, cards, status='final', latest='deep'):
    from backseat_app import report_card as rc
    rc.write_outputs(str(path), cards, status=status, latest=latest)


def test_clock_behind_new_mission_owns_latest(tmp_path):
    """The Jetson boots with a clock that is behind: the new mission CSV sorts
    before the last one. latest.* must still follow it (the link target)."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    m1 = _write_csv(logs / 'dive_20261110T221500Z.csv')
    _final_card(m1, cards)
    assert 'dive_20261110T221500Z.csv' in card(tmp_path, 'latest.txt')
    m2 = Dive(logs / 'dive_20000101T000000Z.csv')       # clock behind
    point(link, m2.path)
    m2.seg(120, 'TRANSECT', 40.0)
    w.poll()
    assert render.latest[-1] == 'deep'
    latest = card(tmp_path, 'latest.txt')
    assert 'dive_20000101T000000Z.csv' in latest and 'IN PROGRESS' in latest
    m2.seg(120, 'TRANSECT', 40.0)
    del w                                                 # power cut, no FINAL card
    w2 = rw.Watcher(link=str(link), out_dir=cards, render=render, clock=Clock(5000.0),
                    dive_dir=str(logs))
    w2.startup()
    latest = card(tmp_path, 'latest.txt')
    assert 'dive_20000101T000000Z.csv' in latest
    assert 'FINAL (completed after restart)' in latest
    s_ = Dive(logs / 'dive_20000101T050000Z.csv')        # the surface session
    point(link, s_.path)
    s_.seg(60, 'TRANSECT', 0.4)
    w2.clock.t += 700
    w2.poll()
    w2.clock.t += 700
    s_.seg(60, 'TRANSECT', 0.4)
    w2.poll()
    w2.finish()
    assert card(tmp_path, 'latest.txt') == latest


def test_startup_other_csv_does_not_steal_latest(tmp_path):
    """At start, a CSV that is not the link target only refreshes latest.* if
    latest.* already comes from it (no name-order decisions)."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    m1 = _write_csv(logs / 'dive_20261110T221500Z.csv')
    _final_card(m1, cards, status='in-progress')
    with open(m1, 'a') as f:                             # grew after its card
        f.write(open(m1).read().splitlines()[-1] + '\n')
    m2 = _write_csv(logs / 'dive_20000101T000000Z.csv')  # newer mission, clock behind
    _final_card(m2, cards, status='final')               # latest.* = m2, FINAL
    point(link, m2)
    before = card(tmp_path, 'latest.txt')
    w.startup()
    assert render.calls == [(os.path.realpath(m1), 'final-restart')]
    assert render.latest == ['own']
    assert card(tmp_path, 'latest.txt') == before


def test_clock_step_at_reboot_keeps_final_restart_card(tmp_path):
    """The card written at the reboot has an mtime older than the CSV (clock
    behind). Freshness is by size, so the first poll does not redraw it."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    m = _write_csv(logs / 'dive_20261110T221500Z.csv')
    future = time.time() + 7200
    os.utime(m, (future, future))                         # written when the clock was ahead
    point(link, m)
    w.startup()
    assert render.calls == [(os.path.realpath(m), 'final-restart')]
    for _ in range(3):
        clock.t += 700
        w.poll()
    assert len(render.calls) == 1
    assert 'FINAL (completed after restart)' in card(tmp_path, 'latest.txt')


def test_growth_after_final_restart_card_renders_in_progress(tmp_path):
    """A watcher restart mid-mission after a gap in the ticks: the card says
    FINAL (completed after restart) until the CSV grows again."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    m = Dive(logs / 'dive_20261110T221500Z.csv')
    m.seg(120, 'TRANSECT', 40.0)
    point(link, m.path)
    w.startup()
    w.poll()
    assert render.calls == [(os.path.realpath(m.path), 'final-restart')]
    m.seg(30, 'TRANSECT', 40.0)                           # the ticks come back
    clock.t += rw.MIN_GAP_S + 1
    w.poll()
    assert render.calls[-1] == (os.path.realpath(m.path), 'in-progress')
    assert 'IN PROGRESS' in card(tmp_path, 'latest.txt')


def test_new_csv_after_startup_is_live(tmp_path):
    """Not started yet and the card is stale: render IN PROGRESS only for a CSV
    that grew since startup() looked at it; else FINAL (completed after restart)."""
    from backseat_app import report_card as rc
    render = FakeRender()
    w, clock, _, logs, link = make_full(tmp_path, render)
    m = _write_csv(logs / 'dive_20261110T221500Z.csv')
    point(link, m)
    w.startup_sizes[os.path.realpath(m)] = os.path.getsize(m)   # seen at startup, no card
    w.poll()
    assert render.calls == [(os.path.realpath(m), 'final-restart')]


def test_finish_keeps_final_restart_label(tmp_path):
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    m = _write_csv(logs / 'dive_20261110T221500Z.csv')
    point(link, m)
    w.startup()
    w.poll()
    w.finish()
    assert render.calls == [(os.path.realpath(m), 'final-restart')]
    assert 'FINAL (completed after restart)' in card(tmp_path, 'dive_20261110T221500Z.txt')


def test_followed_csv_renders_use_deep_mode(tmp_path):
    render = FakeRender()
    w, clock, _, logs, link = make_full(tmp_path, render)
    a = Dive(logs / 'dive_20261110T000000Z.csv')
    point(link, a.path)
    a.seg(60, 'TRANSECT', 40.0)
    w.poll()                                              # startup render
    b = Dive(logs / 'dive_20261111T000000Z.csv')
    point(link, b.path)
    b.seg(60, 'TRANSECT', 40.0)
    clock.t += 700
    w.poll()                                              # switch (a final) + b startup
    clock.t += 700
    b.seg(60, 'TRANSECT', 40.0)
    w.poll()                                              # interval
    w.finish()                                            # stop
    assert len(render.latest) >= 4
    assert set(render.latest) == {'deep'}


def test_live_target_at_startup_is_in_progress_at_first_poll(tmp_path, monkeypatch):
    """startup() saw the link target grow: it is not finalized, and the first poll
    draws it IN PROGRESS even if no row came in between."""
    render = FakeRender()
    w, clock, _, logs, link = make_full(tmp_path, render)
    m = _write_csv(logs / 'dive_20261110T221500Z.csv')
    point(link, m)
    monkeypatch.setattr(w, '_probe_live', lambda path: True)
    w.startup()
    assert render.calls == []
    w.poll()
    assert render.calls == [(os.path.realpath(m), 'in-progress')]


def test_startup_link_target_takes_latest_with_clock_behind(tmp_path):
    """Power cut before the new mission's first card: at the reboot the link target
    (named before the last mission: clock behind) must take latest.*."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    m1 = _write_csv(logs / 'dive_20261110T221500Z.csv')
    _final_card(m1, cards)
    m2 = _write_csv(logs / 'dive_20000101T000000Z.csv', secs=300)   # no card yet
    point(link, m2)
    w.startup()
    assert render.calls == [(os.path.realpath(m2), 'final-restart')]
    latest = card(tmp_path, 'latest.txt')
    assert 'dive_20000101T000000Z.csv' in latest
    assert 'FINAL (completed after restart)' in latest


def test_startup_finalizes_latest_source_outside_newest_three(tmp_path):
    """Clock behind when the mission CSV was made (its name is not among the
    newest 3) and the link already on a surface session when the watcher starts:
    the mission that latest.* comes from must still be finalized."""
    cards = str(tmp_path / 'cards')
    render = inproc(cards)
    w, clock, _, logs, link = make_full(tmp_path, render)
    for i in range(3):                                   # older runs, names sort later
        p = _write_csv(logs / ('dive_2026111%dT000000Z.csv' % i), depth=0.5)
        _final_card(p, cards, status='final', latest='never')
    m = _write_csv(logs / 'dive_20000101T000000Z.csv')   # the mission, clock behind
    _final_card(m, cards, status='in-progress', latest='deep')
    with open(m, 'a') as f:                              # rows after its last card
        f.write(open(m).read().splitlines()[-1] + '\n')
    s_ = _write_csv(logs / 'dive_20000101T050000Z.csv', depth=0.4)   # the surface session
    point(link, s_)
    assert 'IN PROGRESS' in card(tmp_path, 'latest.txt')
    w.startup()
    assert (os.path.realpath(m), 'final-restart') in render.calls
    assert render.latest[render.calls.index((os.path.realpath(m), 'final-restart'))] == 'own'
    latest = card(tmp_path, 'latest.txt')
    assert 'dive_20000101T000000Z.csv' in latest
    assert 'FINAL (completed after restart)' in latest
