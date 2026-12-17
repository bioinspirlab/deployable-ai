"""Per-dive CSV log: one file per backseat start (= one dive).

<dir>/dive_<UTC start>.csv, plus a relative symlink <link> to the newest file.
Layout: '# key: value' header lines, one CSV column-header row, then rows of
row_type tick | det | event (see COLUMNS). The header is written once, at the
mission latch (or after NO_LATCH_HEADER_S without one); rows that come before
it are held in memory and written right after it. tools/plot_dive_csv.py plots
the file.

The caller (the LCM callback thread) never does file I/O or logging after
construction: row(), write_header() and warn() only format text and put it on a
bounded queue (put_nowait, under a lock); a daemon writer thread writes and
flushes it (once per batch) and is the one that logs. A full queue drops the row (counted),
a failed write stops all writing (counted), and close() waits at most `timeout`. The owner (BackseatProcessor) also wraps every call in a
try/except. A file that cannot be created makes this object a no-op.
"""
import collections
import csv
import io
import logging
import math
import numbers
import os
import queue
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

SCHEMA = 3
# tools/plot_dive_csv.py reads the columns by name. Increase SCHEMA when this list changes.
# Schema 2: rudder_preset added after rudder_cmd.
# Schema 3: counts added after target_count (all-class counts on tick rows).
COLUMNS = (
    'row_type', 'utc', 't', 'fs_t', 'depth', 'lat', 'lon', 'state', 'target_count', 'counts',
    'smoothed_signal', 'published', 'go_down', 'speed_cmd', 'rudder_cmd', 'rudder_preset',
    'in_leg', 'leg_depth', 'circle_min', 'circle_max', 'band_min', 'band_max', 'rudder_angle',
    'elevator_angle', 'class', 'conf', 'frame_utime', 'det_seq', 'x0', 'y0', 'x1', 'y1', 'event',
)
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
# Columns that dive_log.extra_vars may fill from the slate. The CSV keeps them in
# deg, like rudder_cmd. The unit string of each slate item selects the conversion
# (see unit_kind): the frontseat LCM unit can differ from the unit in the .nc4 logs.
EXTRA_VAR_COLUMNS = ('rudder_angle', 'elevator_angle')
RAD_UNITS = frozenset(('radian', 'radians', 'rad'))
DEG_UNITS = frozenset(('degree', 'degrees', 'deg', 'arcdeg'))
PREBUFFER_MAX = 5000
NO_LATCH_HEADER_S = 60.0
QUEUE_MAX = 20000
CLOSE_TIMEOUT_S = 2.0
_STOP = object()     # writer-thread sentinel


class _Warning(object):
    """Queue item: the writer thread logs `text` as a WARNING."""
    __slots__ = ('text',)

    def __init__(self, text):
        self.text = text


_FIXED = {'t': '%.3f', 'fs_t': '%.3f', 'depth': '%.2f', 'lat': '%.7f', 'lon': '%.7f',
          'conf': '%.3f', 'x0': '%.4f', 'y0': '%.4f', 'x1': '%.4f', 'y1': '%.4f'}
_COLSET = frozenset(COLUMNS)

# Read at construction time (tests point it at a temp dir).
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def resolve_paths(block):
    """dive_log cfg block -> (dir, link). '' -> <repo>/dive_logs, <repo>/dive.csv."""
    d = block.get('dir') or os.path.join(REPO_ROOT, 'dive_logs')
    link = block.get('link') or os.path.join(REPO_ROOT, 'dive.csv')
    return d, link


def enabled_block(cfg):
    """The dive_log block when enabled, else None (absent block = disabled)."""
    b = cfg.get('dive_log') or {}
    return b if b.get('enabled') else None


def extra_var_columns(cfg):
    """{LRAUV slate name: CSV column} from dive_log.extra_vars (only when enabled)."""
    b = enabled_block(cfg)
    out = {}
    for col, name in sorted(((b or {}).get('extra_vars') or {}).items()):
        if col not in EXTRA_VAR_COLUMNS or not name:
            logger.warning("dive log: extra_vars %s=%r ignored (columns: %s)",
                           col, name, ', '.join(EXTRA_VAR_COLUMNS))
            continue
        out[str(name)] = col
    return out


def unit_kind(unit):
    """Slate unit string -> 'rad', 'deg' or None (unknown). The match ignores case
    and outer spaces. A value that is not a string is unknown."""
    if not isinstance(unit, str):
        return None
    u = unit.strip().lower()
    if u in RAD_UNITS:
        return 'rad'
    if u in DEG_UNITS:
        return 'deg'
    return None


def extra_var_value(col, value, unit):
    """Slate value of an extra_vars column -> CSV value. A rad value becomes deg.
    A deg value does not change. A value with an unknown unit is written raw;
    the 'unit' event row tells the reader. None stays None (blank cell)."""
    if col not in EXTRA_VAR_COLUMNS:
        raise KeyError(col)
    if value is None:
        return None
    v = float(value)
    return math.degrees(v) if unit_kind(unit) == 'rad' else v


def unit_event(col, unit):
    """Text of the 'event' row for the unit of an extra_vars column. The text never
    has '->': tools/plot_dive_csv.py draws such events as state changes. An unknown
    unit can contain '->', so this function changes each '->' in it to '- >'."""
    kind = unit_kind(unit)
    if kind == 'rad':
        return 'unit %s=%s; converted to deg' % (col, unit.strip())
    if kind == 'deg':
        return 'unit %s=%s; written as received' % (col, unit.strip())
    return 'unit %s=%s unknown; raw value written' % (col, repr(unit).replace('->', '- >'))


def slate_request_names(cfg):
    """lrauv_data plus the extra_vars LRAUV names (unchanged when extra_vars is {})."""
    names = list(cfg.get('lrauv_data') or [])
    for name in sorted(extra_var_columns(cfg)):
        if name not in names:
            names.append(name)
    return names


_GIT_SHA = None


def _read1(path):
    with open(path) as f:
        return f.readline().strip()


def _is_sha(s):
    return len(s) in (40, 64) and all(c in '0123456789abcdef' for c in s)


def read_git_sha(repo):
    """First 7 hex digits of HEAD of the checkout at `repo`, read from .git
    (loose ref, packed-refs, detached HEAD, or a worktree's 'gitdir:' file);
    'unknown' on any failure. No subprocess: it must not delay startup."""
    try:
        gitdir = os.path.join(repo, '.git')
        if os.path.isfile(gitdir):                        # worktree / submodule
            line = _read1(gitdir)
            if not line.startswith('gitdir:'):
                return 'unknown'
            gitdir = os.path.normpath(os.path.join(repo, line[len('gitdir:'):].strip()))
        common = gitdir
        if os.path.isfile(os.path.join(gitdir, 'commondir')):
            common = os.path.normpath(os.path.join(gitdir, _read1(os.path.join(gitdir, 'commondir'))))
        head = _read1(os.path.join(gitdir, 'HEAD'))
        if not head.startswith('ref:'):
            return head[:7] if _is_sha(head) else 'unknown'
        ref = head[len('ref:'):].strip()
        for d in (gitdir, common):
            path = os.path.join(d, *ref.split('/'))
            if os.path.isfile(path):
                sha = _read1(path)
                return sha[:7] if _is_sha(sha) else 'unknown'
        for d in (gitdir, common):
            packed = os.path.join(d, 'packed-refs')
            if os.path.isfile(packed):
                with open(packed) as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref and _is_sha(parts[0]):
                            return parts[0][:7]
    except (OSError, UnicodeDecodeError):
        pass
    return 'unknown'


def git_sha():
    """Short HEAD of the repo this code runs from; 'unknown' on failure. Cached."""
    global _GIT_SHA
    if _GIT_SHA is None:
        _GIT_SHA = read_git_sha(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
    return _GIT_SHA


def _open_csv(path):
    """Create the CSV (fails if it exists). Tests replace this."""
    return open(path, 'x', newline='')


def sanitize(value):
    """One-line text without '#' (pandas comment='#' would cut the line there)."""
    if value is None:
        return ''
    s = str(value).replace('#', 'No.')
    return ' '.join(s.splitlines()).strip()


def format_counts(counts):
    """{class: count} -> 'name:count|name:count' for the 'counts' column: non-zero
    only, sorted by name; '' when there are none. ':' and '|' in a name become '_'
    (entries that then share a name are summed), so the cell always splits into
    entries on '|' and each entry into name and count on its one ':'. A count is
    written as an integer when it is integral."""
    merged = {}
    for name, c in counts.items():
        key = str(name).replace(':', '_').replace('|', '_')
        merged[key] = merged.get(key, 0) + c
    parts = []
    for key in sorted(merged):
        c = merged[key]
        if c == 0:
            continue
        if isinstance(c, numbers.Integral):
            txt = str(int(c))
        elif float(c).is_integer():
            txt = str(int(float(c)))
        else:
            txt = '%.6g' % float(c)
        parts.append('%s:%s' % (key, txt))
    return '|'.join(parts)


def iso_utc(t, ms=True):
    """Epoch seconds -> ISO 8601 UTC with 'Z' (milliseconds rounded like t's %.3f)."""
    if ms:
        total_ms = int(round(t * 1000.0))
        dt = datetime.fromtimestamp(total_ms // 1000, timezone.utc)
        return dt.strftime('%Y-%m-%dT%H:%M:%S') + '.%03dZ' % (total_ms % 1000)
    return datetime.fromtimestamp(int(t), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _fmt(col, v):
    if v is None:
        return ''
    if isinstance(v, bool):
        return '1' if v else '0'
    if isinstance(v, str):
        return sanitize(v)
    if col in _FIXED:
        return _FIXED[col] % float(v)
    if isinstance(v, numbers.Integral):
        return str(int(v))
    if isinstance(v, numbers.Real):
        return '%.6g' % float(v)
    return sanitize(v)


class DiveCsvLog:
    def __init__(self, directory, link=None, clock=None, prebuffer_max=PREBUFFER_MAX,
                 queue_max=None):
        self._clock = clock
        self.created = self._now()
        self.path = None
        self._f = None                  # owned by the writer thread once it starts
        self._thread = None
        self.header_written = False     # header item queued (it is never queued twice)
        self.closed = False
        self._buf = collections.deque()   # (line, det class or None) until the header
        self._buf_max = prebuffer_max
        self.dropped = 0                # pre-header buffer overflow (oldest dropped)
        self.dropped_queue_full = 0     # writer queue full (caller side)
        self.dropped_warnings = 0       # warn() items not queued (queue full)
        self.dropped_after_close = 0    # rows offered after close()
        self.dropped_write_error = 0    # items discarded after a failed write (writer side)
        self.caller_errors = 0          # exceptions in the owner's dive-log calls (note_error)
        self._last_error = None
        self._reported = (0, 0)         # (dropped_queue_full, caller_errors) last logged
        self._failed = False
        self._abandon = False
        # Held around check-state + put_nowait only: never I/O, logging or a blocking put.
        self._lock = threading.Lock()
        self._q = queue.Queue(maxsize=QUEUE_MAX if queue_max is None else queue_max)
        try:
            os.makedirs(directory, exist_ok=True)
            base = os.path.join(os.path.abspath(directory),
                                'dive_' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(self.created)))
            for n in range(1000):
                path = base + ('_%d' % n if n else '') + '.csv'
                try:
                    self._f = _open_csv(path)
                except FileExistsError:
                    continue
                self.path = path
                break
            else:
                raise OSError('no free file name for %s' % base)
        except OSError as e:
            logger.error("dive log: cannot create a CSV in %s (%s); running without it",
                         directory, e)
            return
        logger.info("dive log: %s", self.path)
        if link:
            self._point_link(link)
        self._thread = threading.Thread(target=self._writer, name='dive-csv-writer', daemon=True)
        self._thread.start()

    def _now(self):
        return (self._clock or time.time)()

    def _point_link(self, link):
        """Atomically point the relative symlink `link` at this file. A real file
        or directory at `link` is never removed."""
        link = os.path.abspath(link)
        if os.path.lexists(link) and not os.path.islink(link):
            logger.warning("dive log: %s exists and is not a symlink; link not updated", link)
            return
        tmp = '%s.tmp%d' % (link, os.getpid())
        try:
            rel = os.path.relpath(self.path, os.path.dirname(link))
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.symlink(rel, tmp)
            os.replace(tmp, link)
        except OSError as e:
            logger.warning("dive log: cannot point %s at %s (%s)", link, self.path, e)
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ------- caller side: formatting + queueing only (no I/O, no logging) -------
    def _active(self):
        return self._thread is not None and not self.closed

    def _put(self, text):
        """Caller holds self._lock. Count, never log: a logging handler can block."""
        try:
            self._q.put_nowait(text)
        except queue.Full:
            self.dropped_queue_full += 1

    def note_error(self, exc):
        """The owner's dive-log call raised: count it; the writer thread logs it."""
        self.caller_errors += 1
        self._last_error = exc

    def warn(self, text):
        """Queue `text` for the writer thread to log as a WARNING. The caller (the
        LCM thread) does not log. Returns True only when the item is queued. A full
        queue increments dropped_warnings (not dropped_queue_full). After close() or
        with no file, it returns False and counts nothing."""
        if self._thread is None:
            return False
        with self._lock:
            if self.closed:
                return False
            try:
                self._q.put_nowait(_Warning(text))
            except queue.Full:
                self.dropped_warnings += 1
                return False
            return True

    def header_overdue(self):
        """True when no header yet and NO_LATCH_HEADER_S passed since creation."""
        return (self._active() and not self.header_written
                and self._now() - self.created >= NO_LATCH_HEADER_S)

    def write_header(self, meta, classes=None):
        """Queue the '# key: value' lines (once), the column row and the held rows
        as one item. Held 'det' rows whose class is not in `classes` are dropped
        (classes empty/None = keep all), so the filter is the one in force now."""
        if self._thread is None:
            return
        keep = set(classes) if classes else None
        with self._lock:
            if self.closed or self.header_written:
                return
            self.header_written = True
            items = [('schema', SCHEMA), ('start_utc', iso_utc(self.created, ms=False))]
            items += list(meta.items())
            items += [('columns', ','.join(COLUMNS)), ('units', UNITS)]
            if self.dropped:
                items.append(('dropped_prebuffer_rows', self.dropped))
            parts = ['# %s: %s\n' % (sanitize(k), sanitize(v)) for k, v in items]
            parts.append(','.join(COLUMNS) + '\n')
            parts += [line for line, cls in self._buf
                      if keep is None or cls is None or cls in keep]
            self._buf.clear()
            self._put(''.join(parts))

    def row(self, row_type, **fields):
        """One row; utc/t = now (wall). Unknown column names raise ValueError.
        Before the header, rows are held in memory (det rows unfiltered)."""
        if self._thread is None:
            return
        unknown = set(fields) - _COLSET
        if unknown:
            raise ValueError('dive log: unknown column(s) %s' % ', '.join(sorted(unknown)))
        t = self._now()
        fields['row_type'] = row_type
        fields['t'] = t
        fields['utc'] = iso_utc(t)
        out = io.StringIO()
        csv.writer(out, lineterminator='\n').writerow(
            [_fmt(c, fields.get(c)) for c in COLUMNS])
        line = out.getvalue()
        with self._lock:
            if self.closed:              # the sentinel is (or will never be) queued
                self.dropped_after_close += 1
                return
            if self.header_written:
                self._put(line)
                return
            if len(self._buf) >= self._buf_max:
                self._buf.popleft()
                self.dropped += 1
            self._buf.append((line, fields.get('class') if row_type == 'det' else None))

    def drain(self, timeout=5.0):
        """Wait (event-driven) until every queued item is written and flushed;
        False on timeout. For tests and tools, never the LCM thread."""
        if self._thread is None:
            return True
        q = self._q
        with q.all_tasks_done:
            return q.all_tasks_done.wait_for(lambda: not q.unfinished_tasks, timeout)

    def close(self, timeout=CLOSE_TIMEOUT_S):
        """Idempotent. Stops the writer after the queued rows, waiting at most
        `timeout` s (then it is left behind; it is a daemon thread). Rows still
        held (no header yet) are lost; the owner writes the header first."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            if self._thread is None:
                return
            try:
                self._q.put_nowait(_STOP)
            except queue.Full:
                self._abandon = True     # stop after the current batch; queued rows are lost
        self._thread.join(timeout)
        # Shutdown path only (after the hardware is disabled): the writer reports
        # the counts itself unless it is stuck.
        if self._thread.is_alive():
            logger.warning("dive log: writer did not finish within %.1f s; %s may be incomplete "
                           "(%d row(s) dropped, queue full; %d dive-log error(s))", timeout,
                           self.path, self.dropped_queue_full, self.caller_errors)

    # ---------------- writer thread: the only file I/O ----------------
    def _writer(self):
        q, f = self._q, self._f
        while True:
            batch = [q.get()]
            while True:
                try:
                    batch.append(q.get_nowait())
                except queue.Empty:
                    break
            stop = False
            try:
                for item in batch:
                    if item is _STOP:
                        stop = True
                    elif isinstance(item, _Warning):
                        logger.warning("dive log: %s", item.text)
                    elif self._failed:
                        self.dropped_write_error += 1
                    else:
                        try:
                            f.write(item)
                        except (OSError, ValueError) as e:
                            self.dropped_write_error += 1
                            self._fail(f, e)
                if not self._failed:
                    try:
                        f.flush()
                    except (OSError, ValueError) as e:
                        self._fail(f, e)
                self._report()
            finally:
                for _ in batch:
                    q.task_done()
            if stop or self._abandon:
                if not self._failed:
                    try:
                        f.close()
                    except (OSError, ValueError) as e:
                        logger.error("dive log: closing %s failed (%s)", self.path, e)
                self._report()
                if self.dropped_write_error:
                    logger.warning("dive log: %d item(s) discarded after the write error",
                                   self.dropped_write_error)
                return

    def _report(self):
        """Writer thread: log the caller-side counters when they grew."""
        now = (self.dropped_queue_full, self.caller_errors)
        if now == self._reported:
            return
        grew_errors = now[1] > self._reported[1]
        self._reported = now
        err = self._last_error if grew_errors else None
        logger.warning("dive log: %d row(s) dropped (writer queue full), %d error(s) in "
                       "dive-log calls on the LCM thread%s; strategy unaffected", now[0], now[1],
                       '' if err is None else ' (last: %r)' % (err,),
                       exc_info=(type(err), err, err.__traceback__) if err is not None else None)

    def _fail(self, f, e):
        """First write/flush error: log once, close the file, write nothing more
        (so no partial row is followed by more rows or a second header)."""
        self._failed = True
        logger.error("dive log: write to %s failed (%s); CSV logging stopped", self.path, e)
        try:
            f.close()
        except (OSError, ValueError):
            pass
