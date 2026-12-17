"""Report-card watcher: its own systemd service (scripts/report_card.service).

It follows the dive CSV through the dive.csv link and renders the mission report
card (backseat_app/report_card.py) in a child process.

No decision uses the wall clock (the Jetson can boot with a wrong clock):
a card is fresh when the CSV size written on its 'Log file:' line equals the
CSV size now; a CSV is live when it grows while the watcher looks at it.

At start, before anything else (startup()):
  - it watches the dive.csv link target for LIVE_PROBE_S: if it grows, the
    backseat is writing it (a watcher restart during a mission).
  - each of the newest STARTUP_SCAN dive CSVs (by name), the CSV latest.*
    comes from, and the link target that has no fresh FINAL card gets a card marked "FINAL (completed after
    restart)": the backseat went off (power cut or shutdown) before a FINAL card
    was written. The link target goes last and may take latest.* (mode deep);
    the others only refresh latest.* if it already comes from them (mode own).
    A live link target is not finalized.
  - if latest.* is missing, it is made again: the link target first, then the
    others, newest name first.
Then, while it runs:
  - every interval_s, but only if the CSV grew;
  - 60 s after a triggered behaviour ends;
  - once per surfacing: depth under surface_depth_m for 30 s after the vehicle
    was deeper than 10 m;
  - once at start, if the card of the current CSV is older than the CSV;
  - when the link moves to a new CSV: the old CSV gets a FINAL card, unless its
    card already says FINAL and is fresh;
  - when the CSV grows after a FINAL card (a restart mid-mission): IN PROGRESS;
  - on SIGTERM/SIGINT: one FINAL card, then exit 0. All stop work shares one
    STOP_BUDGET_S budget (systemd TimeoutStopSec=30).
Every render of the CSV the link points at uses latest mode "deep":
report_card.py writes latest.* when that CSV is a real dive (deeper than 10 m
for 30 s), whatever its name. The backseat points the link at each new CSV, so
it is the newest. A surface session is not a real dive and never replaces the
card of the last mission.

Isolation: the backseat does not start, wait for or know about this process.
This module reads files only. It must not import LCM, the backseat app,
dive_log or matplotlib (tests check this). A render runs in a child process
with a timeout, so a crash or a hang in matplotlib stops only that child.
Never two renders at once: the loop waits for each render.

Usage: python -m backseat_app.report_card_watcher [-c app_cfg.yaml] [--poll-s 10]
"""
import argparse
import csv
import glob
import logging
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

import yaml

logger = logging.getLogger('report_card')

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
DEFAULT_CFG = os.path.join(REPO_ROOT, 'backseat_app', 'config', 'app_cfg.yaml')
DEFAULTS = {'enabled': True, 'dir': '', 'interval_s': 600.0, 'surface_depth_m': 2.0,
            'timeout_s': 120.0}
LOG_FORMAT = '%(asctime)s %(levelname)s %(name)s: %(message)s'
# The same as report_card.SEARCH_STATES and report_card.STATUS_LABELS (tests check).
SEARCH_STATES = frozenset(('TRANSECT', 'YOYO_ASCENDING', 'YOYO_DESCENDING'))
STATUS_LABELS = {'in-progress': 'IN PROGRESS', 'final': 'FINAL',
                 'final-restart': 'FINAL (completed after restart)'}
FINAL_STATUSES = ('final', 'final-restart')
POLL_S = 10.0
EPISODE_DELAY_S = 60.0       # render this long after a behaviour ends
SURFACE_HOLD_S = 30.0        # CSV time at the surface before a surfacing render
DEEP_M = 10.0                # a surfacing counts only after this depth
MIN_GAP_S = 30.0             # between two renders (the start of each)
STARTUP_SCAN = 3             # newest dive CSVs checked at start
LIVE_PROBE_S = 3.0           # startup: watch the link target this long for growth
LIVE_PROBE_STEP_S = 0.5
STOP_BUDGET_S = 25.0         # all work after SIGTERM (systemd TimeoutStopSec=30)
FINAL_TIMEOUT_S = 20.0       # the stop render, at most
MIN_FINAL_S = 3.0            # less stop budget than this: no stop render
SETTLE_MAX_S = 3.0           # wait for the CSV to stop growing before the stop render
SETTLE_STEP_S = 0.5
READ_CHUNK = 8 * 1024 * 1024
# The 'Log file: <name> (<bytes> bytes)' line of a text card (report_card.py).
_LOG_LINE = re.compile(r'^Log file: (.*) \((\d+) bytes\)$')
# Column positions when the file has no column row (the same in schema 2 and 3).
DEFAULT_COLS = {'row_type': 0, 't': 2, 'depth': 4, 'state': 7}


# ---------------------------------------------------------------- config
def _positive(v):
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v > 0)


def _text_or_default(block, key, what):
    v = block.get(key, '') if isinstance(block, dict) else ''
    if v is not None and not isinstance(v, str):
        logger.warning('%s=%r is not text; using the default', what, v)
        v = ''
    return v or ''


def load_config(path):
    """app_cfg.yaml -> {enabled, dir, interval_s, surface_depth_m, timeout_s, link,
    dive_dir}. A missing or bad file or value gives the default and a log line;
    never raises."""
    raw = {}
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except Exception as e:      # missing file, YAML error, permissions
        logger.warning('config %s not read (%s); using defaults', path, e)
    if not isinstance(raw, dict):
        if raw is not None:
            logger.warning('config %s is not a mapping; using defaults', path)
        raw = {}
    block = raw.get('report_card')
    if block is None:
        block = {}
    if not isinstance(block, dict):
        logger.warning('report_card block is not a mapping; using defaults')
        block = {}
    cfg = {}
    en = block.get('enabled', DEFAULTS['enabled'])
    if not isinstance(en, bool):
        logger.warning('report_card.enabled=%r is not true/false; using true', en)
        en = True
    cfg['enabled'] = en
    for key in ('interval_s', 'surface_depth_m', 'timeout_s'):
        v = block.get(key, DEFAULTS[key])
        if not _positive(v):
            logger.warning('report_card.%s=%r is not a positive number; using %s',
                           key, v, DEFAULTS[key])
            v = DEFAULTS[key]
        cfg[key] = float(v)
    cfg['dir'] = (_text_or_default(block, 'dir', 'report_card.dir')
                  or os.path.join(REPO_ROOT, 'report_card'))
    dl = raw.get('dive_log')
    # Same defaults as dive_log.resolve_paths (a test checks it).
    cfg['link'] = (_text_or_default(dl, 'link', 'dive_log.link')
                   or os.path.join(REPO_ROOT, 'dive.csv'))
    cfg['dive_dir'] = (_text_or_default(dl, 'dir', 'dive_log.dir')
                       or os.path.join(REPO_ROOT, 'dive_logs'))
    return cfg


def _num(s):
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class Stop(object):
    """Stop request with one shared time budget. set() is safe in a signal
    handler: it only stores a number (no lock)."""

    def __init__(self, budget_s=STOP_BUDGET_S):
        self.budget_s = budget_s
        self.at = None

    def set(self):
        if self.at is None:
            self.at = time.monotonic()

    def is_set(self):
        return self.at is not None

    def remaining(self):
        if self.at is None:
            return self.budget_s
        return self.budget_s - (time.monotonic() - self.at)


# ---------------------------------------------------------------- renderer
class SubprocessRenderer(object):
    """Runs `python -m backseat_app.report_card CSV -o DIR --status S` in its own
    process group. Returns True on exit 0; else False, and last_error says why.
    A timeout kills the whole group. After a stop request, a normal render is
    killed at once, and a FINAL render when the stop budget is used up."""

    def __init__(self, out_dir, timeout_s=120.0, surface_depth_m=2.0, cmd=None,
                 should_stop=None, stop_remaining=None):
        self.out_dir = out_dir
        self.timeout_s = timeout_s
        self.surface_depth_m = surface_depth_m
        self.cmd = list(cmd) if cmd else [sys.executable, '-m', 'backseat_app.report_card']
        self.should_stop = should_stop
        self.stop_remaining = stop_remaining
        self.last_error = ''

    def __call__(self, path, status='in-progress', timeout=None, latest='auto'):
        self.last_error = ''
        # `timeout` (the stop render) can only make the limit shorter.
        timeout = self.timeout_s if timeout is None else min(timeout, self.timeout_s)
        argv = self.cmd + [path, '-o', self.out_dir, '--surface-depth-m',
                           '%g' % self.surface_depth_m, '--status', status, '--latest', latest]
        env = dict(os.environ)
        env.setdefault('MPLBACKEND', 'Agg')
        with tempfile.TemporaryFile() as err:
            try:
                p = subprocess.Popen(argv, cwd=REPO_ROOT, env=env, stdin=subprocess.DEVNULL,
                                     stderr=err, start_new_session=True)
            except OSError as e:
                self.last_error = 'could not start (%s)' % e
                return False
            deadline = time.monotonic() + timeout
            while True:
                try:
                    rc = p.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self.should_stop is not None and self.should_stop():
                    if status == 'in-progress':
                        self._kill(p)
                        self.last_error = 'killed: stop requested'
                        return False
                    if self.stop_remaining is not None and self.stop_remaining() <= 0:
                        self._kill(p)
                        self.last_error = 'killed: stop time budget used up'
                        return False
                if time.monotonic() >= deadline:
                    self._kill(p)
                    self.last_error = 'killed after %.0f s (timeout)' % timeout
                    return False
            if rc != 0:
                tail = self._tail(err)
                last = [l for l in tail.splitlines() if l.strip()]
                self.last_error = 'exit %s: %s' % (rc, last[-1].strip() if last else 'no stderr')
                if tail.strip():
                    logger.warning('render stderr (end):\n%s', tail.rstrip())
                return False
        return True

    @staticmethod
    def _tail(f, n=4000):
        try:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode('utf-8', 'replace')
        except OSError:
            return ''

    @staticmethod
    def _kill(p):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logger.error('render process %d did not exit after SIGKILL', p.pid)


# ---------------------------------------------------------------- watcher
class Watcher(object):
    """Follows the CSV and decides when to render. poll() does one step; the
    clocks and the render function are injectable for tests."""

    def __init__(self, link, out_dir, render, clock=time.monotonic, interval_s=600.0,
                 surface_depth_m=2.0, timeout_s=120.0, dive_dir=None):
        self.link = link
        self.out_dir = out_dir
        self.render = render
        self.clock = clock
        self.startup_sizes = {}      # CSV -> size when startup() looked at it
        self.interval_s = interval_s
        self.surface_depth_m = surface_depth_m
        self.timeout_s = timeout_s
        self.dive_dir = dive_dir
        self.started = False         # the first file was seen (startup render handled)
        self.current = None
        self.last_render = None      # clock() at the start of the last render
        self.render_log = []         # (clock, reason)
        self.render_results = []     # (ok, reason)
        self._new_file(None)

    # ---- cards ----
    def _card_state(self, path):
        """(status of <stem>.txt or None, card fresh). Fresh: the CSV size on the
        card's 'Log file:' line equals the CSV size now (no clock involved)."""
        stem = os.path.splitext(os.path.basename(path))[0]
        status, size = None, None
        try:
            with open(os.path.join(self.out_dir, stem + '.txt'), errors='replace') as f:
                first = f.readline().rstrip()
                for line in f:
                    m = _LOG_LINE.match(line.rstrip('\n'))
                    if m:
                        size = int(m.group(2))
                        break
            fresh = size is not None and size == os.path.getsize(path)
        except OSError:
            return None, False
        for key in ('final-restart', 'final', 'in-progress'):
            if first.endswith(' - ' + STATUS_LABELS[key]):
                status = key
                break
        return status, fresh

    def _is_final(self, path):
        st, fresh = self._card_state(path)
        return st in FINAL_STATUSES and fresh

    def _link_target(self):
        try:
            real = os.path.realpath(self.link)
            return real if os.path.isfile(real) else None
        except OSError:
            return None

    def _latest_source_csv(self, dirs):
        """The CSV latest.txt was made from (its 'Log file:' line), if it is in dirs."""
        try:
            with open(os.path.join(self.out_dir, 'latest.txt'), errors='replace') as f:
                for line in f:
                    m = _LOG_LINE.match(line.rstrip('\n'))
                    if m:
                        name = os.path.basename(m.group(1))
                        for d in dirs:
                            p = os.path.join(d, name)
                            if os.path.isfile(p):
                                return os.path.realpath(p)
                        return None
        except OSError:
            pass
        return None

    def _probe_live(self, path):
        """True if the CSV grows within LIVE_PROBE_S (monotonic time only)."""
        try:
            size = os.path.getsize(path)
            end = time.monotonic() + LIVE_PROBE_S
            while time.monotonic() < end:
                time.sleep(min(LIVE_PROBE_STEP_S, max(0.0, end - time.monotonic())))
                if os.path.getsize(path) != size:
                    return True
        except OSError:
            pass
        return False

    # ---- startup ----
    def startup(self):
        """Finish the cards the last run left IN PROGRESS. Never raises."""
        try:
            self._startup()
        except Exception:
            logger.exception('startup check failed')

    def _startup(self):
        target = self._link_target()
        dirs = []
        for d in (self.dive_dir, os.path.dirname(target) if target else None):
            if d and os.path.isdir(d) and os.path.realpath(d) not in dirs:
                dirs.append(os.path.realpath(d))
        found = set()
        for d in dirs:
            found.update(os.path.realpath(p) for p in glob.glob(os.path.join(d, 'dive_*.csv')))
        newest = sorted(found, key=os.path.basename)[-STARTUP_SCAN:]
        others = [p for p in newest if p != target]
        # The CSV latest.* comes from, also when its name is not among the newest
        # (clock behind) and the link already moved on (watcher restart during a
        # surface session): it may still be IN PROGRESS.
        src = self._latest_source_csv(dirs)
        if src and src != target and src not in others:
            others.insert(0, src)
        live = bool(target) and self._probe_live(target)
        # Sizes of the CSVs nobody writes now. A live target is left out: _poll
        # treats it as live (IN PROGRESS), even if no row comes before the first poll.
        for p in others + ([target] if target and not live else []):
            try:
                self.startup_sizes[p] = os.path.getsize(p)
            except OSError:
                pass
        logger.info('startup: link target %s%s; %d other dive CSV(s) in %s',
                    target or '-', ' (live: the backseat is writing it)' if live else '',
                    len(others), ', '.join(dirs) or '-')
        rendered = set()
        # The others never take latest.* from another CSV (mode own), except when
        # latest.* is missing: then name order (auto) decides among them.
        have_latest = os.path.exists(os.path.join(self.out_dir, 'latest.txt'))
        for p in others:
            if not self._is_final(p):
                self._do_render(p, 'final-restart', 'startup finalize',
                                latest='own' if have_latest else 'auto')
                rendered.add(p)
        # The link target last: it is the newest CSV, whatever the clock says.
        if target and not live and not self._is_final(target):
            self._do_render(target, 'final-restart', 'startup finalize', latest='deep')
            rendered.add(target)
        if os.path.exists(os.path.join(self.out_dir, 'latest.txt')):
            return
        order = ([(target, 'deep')] if target and not live else []) + \
            [(p, 'auto') for p in reversed(others)]
        for p, mode in order:
            if p in rendered:
                continue                     # rendered above and it gave no latest.*
            status = self._card_state(p)[0] or 'final-restart'
            self._do_render(p, status, 'rebuild latest', latest=mode)
            if os.path.exists(os.path.join(self.out_dir, 'latest.txt')):
                return

    # ---- file tracking ----
    def _new_file(self, path):
        self.current = path
        self.offset = 0
        self.ino = None
        self.cols = None
        self.has_rows = False
        self.rendered_offset = 0
        self.last_depth = None
        self.deep_armed = False
        self.below_since = None
        self.surface_pending = False
        self.in_episode = False
        self.episode_due = None
        self.card_final = False      # the newest card of this CSV is FINAL

    def _resolve(self):
        try:
            real = os.path.realpath(self.link)
            if os.path.isfile(real):
                return real
        except OSError:
            pass
        # The link is missing: keep the file we follow, if it is still there.
        if self.current is not None and os.path.isfile(self.current):
            return self.current
        return None

    def _read(self):
        """Read complete lines appended since the last read."""
        path = self.current
        if path is None:
            return
        try:
            st = os.stat(path)
        except OSError:
            return
        if self.ino is not None and (st.st_ino != self.ino or st.st_size < self.offset):
            logger.warning('%s was replaced or truncated: reading it again', path)
            self._new_file(path)
        self.ino = st.st_ino
        if st.st_size <= self.offset:
            return
        try:
            with open(path, 'rb') as f:
                f.seek(self.offset)
                while True:
                    data = f.read(READ_CHUNK)
                    if not data:
                        return
                    end = data.rfind(b'\n')
                    if end < 0:
                        return               # a partial line only: read it next time
                    self.offset += end + 1
                    for line in data[:end + 1].decode('utf-8', 'replace').split('\n')[:-1]:
                        self._line(line)
                    if end + 1 < len(data):
                        f.seek(self.offset)
        except OSError as e:
            logger.warning('cannot read %s (%s)', path, e)

    def _line(self, line):
        if not line.strip():
            return
        if line.startswith('#'):
            if line.startswith('# columns:') and self.cols is None:
                names = [c.strip() for c in line.split(':', 1)[1].split(',')]
                self.cols = {c: k for k, c in enumerate(names)}
            return
        if '\x00' in line or line.count('"') % 2:
            return
        try:
            row = next(csv.reader([line]))
        except (csv.Error, StopIteration):
            return
        if row and row[0] == 'row_type':
            self.cols = {c.strip(): k for k, c in enumerate(row)}
            return
        if self.cols is None:
            self.cols = dict(DEFAULT_COLS)
        if not row or row[0] != 'tick':
            return
        try:
            t = _num(row[self.cols['t']])
            depth = _num(row[self.cols['depth']])
            state = row[self.cols['state']].strip() if 'state' in self.cols else ''
        except (KeyError, IndexError):
            return
        if t is None or depth is None:
            return
        self.has_rows = True
        self.last_depth = depth
        # Surfacing: under surface_depth_m for SURFACE_HOLD_S (CSV time),
        # after the vehicle was deeper than DEEP_M. One per surfacing.
        if depth > DEEP_M:
            self.deep_armed = True
            self.below_since = None
        elif self.deep_armed and depth < self.surface_depth_m:
            if self.below_since is None:
                self.below_since = t
            if t - self.below_since >= SURFACE_HOLD_S:
                self.surface_pending = True
                self.deep_armed = False
                self.below_since = None
        else:
            self.below_since = None
        if state:
            in_ep = state not in SEARCH_STATES
            if self.in_episode and not in_ep and self.episode_due is None:
                self.episode_due = self.clock() + EPISODE_DELAY_S
            self.in_episode = in_ep

    # ---- decisions ----
    def _do_render(self, path, status, reason, timeout=None, latest='deep'):
        now = self.clock()
        self.render_log.append((now, reason))
        self.last_render = now
        if path == self.current:
            self.rendered_offset = self.offset
        logger.info('render (%s, %s): %s', reason, STATUS_LABELS.get(status, status), path)
        t0 = time.monotonic()
        try:
            ok = bool(self.render(path, status=status, timeout=timeout, latest=latest))
            why = getattr(self.render, 'last_error', '') or 'failed'
        except Exception as e:
            logger.exception('render raised')
            ok, why = False, 'raised %r' % (e,)
        self.render_results.append((ok, reason))
        if path == self.current:
            self.card_final = status in FINAL_STATUSES
        if ok:
            logger.info('render done (%s) in %.1f s', reason, time.monotonic() - t0)
        else:
            logger.error('render FAILED (%s, %s) after %.1f s: %s: %s', reason,
                         STATUS_LABELS.get(status, status), time.monotonic() - t0, why, path)
        return ok

    def poll(self):
        """One step. Never raises."""
        try:
            self._poll()
        except Exception:
            logger.exception('poll failed; next poll in a moment')

    def _poll(self):
        path = self._resolve()
        if path != self.current:
            old = self.current
            if old is not None and os.path.isfile(old):
                self._read()                       # the last rows of the old file
                if not self._is_final(old):
                    self._do_render(old, 'final', 'file switch')
            if path is not None:
                logger.info('following %s', path)
            self._new_file(path)
        if path is None:
            return
        self._read()
        now = self.clock()
        if not self.started:
            if not self.has_rows:
                return                             # wait for the first tick row
            self.started = True
            # Rows read at startup are history: no surfacing/episode renders for them.
            self.surface_pending = False
            self.episode_due = None
            status, fresh = self._card_state(path)
            if fresh:
                logger.info('card of %s is up to date', path)
                self.rendered_offset = self.offset
                self.last_render = now
                self.card_final = status in FINAL_STATUSES
            elif self._grew_since_startup(path):
                self._do_render(path, 'in-progress', 'startup')
            else:
                # Not written since startup() looked at it: never IN PROGRESS.
                self._do_render(path, 'final-restart', 'startup finalize')
            return
        reason = None
        grown = self.has_rows and self.offset > self.rendered_offset
        if self.card_final and grown:
            reason = 'grew after final card'
        elif self.surface_pending:
            reason = 'surfacing'
        elif self.episode_due is not None and now >= self.episode_due:
            reason = 'episode end'
        elif self.has_rows and self.offset > self.rendered_offset and (
                self.last_render is None or now - self.last_render >= self.interval_s):
            reason = 'interval'
        if reason is None:
            return
        if self.last_render is not None and now - self.last_render < MIN_GAP_S:
            return                                 # keep it pending
        self.surface_pending = False
        if self.episode_due is not None and now >= self.episode_due:
            self.episode_due = None
        self._do_render(path, 'in-progress', reason)

    def _grew_since_startup(self, path):
        """A CSV startup() did not see (a new one) or that grew since: live."""
        if path not in self.startup_sizes:
            return True
        try:
            return os.path.getsize(path) != self.startup_sizes[path]
        except OSError:
            return False

    def _settle(self, max_s):
        """Wait (at most max_s) until the CSV size stops changing: the backseat
        may still be closing it."""
        if self.current is None or max_s <= 0:
            return
        end = time.monotonic() + max_s
        try:
            last = os.path.getsize(self.current)
            while time.monotonic() < end:
                time.sleep(min(SETTLE_STEP_S, max(0.0, end - time.monotonic())))
                size = os.path.getsize(self.current)
                if size == last:
                    return
                last = size
        except OSError:
            pass

    def finish(self, stop=None):
        """The stop render: the newest rows, marked FINAL, inside the stop budget."""
        try:
            t0 = time.monotonic()
            remaining = getattr(stop, 'remaining', None)
            budget = remaining() if remaining is not None else SETTLE_MAX_S + FINAL_TIMEOUT_S
            path = self._resolve()
            if path is not None and path != self.current:
                self._new_file(path)
            if self.current is None:
                logger.info('stop: no dive CSV, no final card')
                return
            self._settle(min(SETTLE_MAX_S, budget - MIN_FINAL_S))
            self._read()
            if self._is_final(self.current):
                logger.info('stop: the card of %s is already FINAL', self.current)
                return
            timeout = min(FINAL_TIMEOUT_S, budget - (time.monotonic() - t0))
            if timeout < MIN_FINAL_S:
                logger.warning('stop: %.1f s of the stop budget left; no final card', timeout)
                return
            self._do_render(self.current, 'final', 'stop', timeout=timeout)
        except Exception:
            logger.exception('final render failed')

    def run(self, stop, poll_s=POLL_S):
        """startup(), then poll until stop.is_set(), then finish(stop)."""
        self.startup()                       # before anything else, even if stopping
        while not stop.is_set():
            self.poll()
            end = time.monotonic() + poll_s
            # Short sleeps: a signal handler that sets `stop` is seen within 0.2 s.
            while not stop.is_set() and time.monotonic() < end:
                time.sleep(min(0.2, max(0.0, end - time.monotonic())))
        self.finish(stop)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Render the mission report card when the dive CSV changes.')
    ap.add_argument('-c', '--config', default=DEFAULT_CFG)
    ap.add_argument('--poll-s', type=float, default=POLL_S)
    args = ap.parse_args(argv)
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format=LOG_FORMAT)
    stop = Stop(STOP_BUDGET_S)

    def on_signal(signum, frame):
        stop.set()                       # no logging or locks in the handler
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    cfg = load_config(args.config)
    if not cfg['enabled']:
        # Stay up: an exit would make systemd (Restart=always) start it again and again.
        logger.info('disabled in %s (report_card.enabled: false); idle', args.config)
        while not stop.is_set():
            time.sleep(0.5)
        logger.info('stopped')
        return 0
    logger.info('start: CSV link %s, dive logs %s, cards in %s, every %.0f s if the CSV grew, '
                'surface < %.1f m, render timeout %.0f s', cfg['link'], cfg['dive_dir'],
                cfg['dir'], cfg['interval_s'], cfg['surface_depth_m'], cfg['timeout_s'])
    renderer = SubprocessRenderer(cfg['dir'], timeout_s=cfg['timeout_s'],
                                  surface_depth_m=cfg['surface_depth_m'],
                                  should_stop=stop.is_set, stop_remaining=stop.remaining)
    w = Watcher(cfg['link'], cfg['dir'], renderer, interval_s=cfg['interval_s'],
                surface_depth_m=cfg['surface_depth_m'], timeout_s=cfg['timeout_s'],
                dive_dir=cfg['dive_dir'])
    w.run(stop, poll_s=args.poll_s)
    logger.info('stopped (%.1f s of the stop budget left)', stop.remaining())
    return 0


if __name__ == '__main__':
    sys.exit(main())
