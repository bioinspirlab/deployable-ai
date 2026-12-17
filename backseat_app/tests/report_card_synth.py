"""Synthetic dive CSVs (schema 3) for the report-card tests and the sample card.

The row order follows processing.py _dive_tick: the tick row (new state), then
the strategy event row, then the 'PREV -> NEW' state-change row.
"""
import csv
import io
import math
from datetime import datetime, timezone

SCHEMA2_COLUMNS = (
    'row_type', 'utc', 't', 'fs_t', 'depth', 'lat', 'lon', 'state', 'target_count',
    'smoothed_signal', 'published', 'go_down', 'speed_cmd', 'rudder_cmd', 'rudder_preset',
    'in_leg', 'leg_depth', 'circle_min', 'circle_max', 'band_min', 'band_max', 'rudder_angle',
    'elevator_angle', 'class', 'conf', 'frame_utime', 'det_seq', 'x0', 'y0', 'x1', 'y1', 'event',
)
SCHEMA3_COLUMNS = SCHEMA2_COLUMNS[:9] + ('counts',) + SCHEMA2_COLUMNS[9:]

T0 = 1794348900.0     # 2026-11-10T22:15:00Z


def iso(t):
    ms = int(round(t * 1000.0))
    return (datetime.fromtimestamp(ms // 1000, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
            + '.%03dZ' % (ms % 1000))


class DiveBuilder(object):
    """Collects rows; text() returns the whole CSV file."""

    def __init__(self, strategy='hockey_stop', targets=('Apolemia', 'Praya dubia'),
                 schema=3, meta=True, column_row=True, deployment='Triton62', t0=T0,
                 latched=True):
        self.strategy = strategy
        self.latched = latched
        self.targets = list(targets)
        self.schema = schema
        self.columns = SCHEMA3_COLUMNS if schema >= 3 else SCHEMA2_COLUMNS
        self.meta = meta
        self.column_row = column_row
        self.deployment = deployment
        self.t0 = t0
        self.rows = []
        self.state = None
        self.depth = 0.0
        self.lat = None
        self.lon = None

    # ---- rows ----
    def _row(self, **kw):
        out = io.StringIO()
        csv.writer(out, lineterminator='\n').writerow(
            ['' if kw.get(c) is None else kw.get(c) for c in self.columns])
        self.rows.append(out.getvalue())

    def _veh(self, t, depth=None):
        d = self.depth if depth is None else depth
        return dict(utc=iso(t), t='%.3f' % t, depth='%.2f' % d,
                    lat=None if self.lat is None else '%.7f' % self.lat,
                    lon=None if self.lon is None else '%.7f' % self.lon, state=self.state)

    def tick(self, t, depth, state, counts=None, event=None):
        """One tick; then the strategy event (if any) and the state-change row."""
        prev = self.state
        self.depth = depth
        self.state = state
        kw = self._veh(t, depth)
        counts = counts or {}
        kw['target_count'] = sum(v for k, v in counts.items() if k in self.targets)
        if self.schema >= 3:
            kw['counts'] = '|'.join('%s:%d' % (k, v) for k, v in counts.items() if v)
        kw['published'] = 1
        self._row(row_type='tick', **kw)
        if event:
            self.event(t, event)
        if prev is not None and prev != state:
            self.event(t, '%s -> %s' % (prev, state))

    def det(self, t, cls, conf=0.6, depth=None):
        kw = self._veh(t, depth)
        kw['class'] = cls
        kw['conf'] = '%.3f' % conf
        self._row(row_type='det', **kw)

    def event(self, t, text):
        kw = self._veh(t)
        kw['event'] = text
        self._row(row_type='event', **kw)

    # ---- file ----
    def header_text(self):
        out = ''
        if self.meta:
            items = [('schema', self.schema), ('start_utc', iso(self.t0)[:19] + 'Z'),
                     ('strategy', self.strategy), ('strategy_id', 2),
                     ('latched', {True: 'true', False: 'false'}.get(self.latched)),
                     ('targets', '|'.join(self.targets)), ('conf_threshold', 0.4),
                     ('model', '/models/triton_v3.pt'), ('deployment', self.deployment),
                     ('git_sha', 'abc1234'), ('columns', ','.join(self.columns))]
            # latched=None: an old header without the key (before schema 3).
            out += ''.join('# %s: %s\n' % kv for kv in items if kv[1] is not None)
        if self.column_row:
            out += ','.join(self.columns) + '\n'
        return out

    def text(self, tail=''):
        return self.header_text() + ''.join(self.rows) + tail

    def write(self, path, tail=''):
        with open(str(path), 'w', newline='') as f:
            f.write(self.text(tail))
        return path


# ---------------------------------------------------------------- scenarios
def run_segment(b, t, dur, state, depth_fn, counts_fn=None, event=None, step=1.0, dets_fn=None):
    """Ticks from t to t+dur (exclusive) at `step` s. The first tick carries
    `event`. depth_fn(t) -> depth. counts_fn(t) -> {cls: n}. dets_fn(t) -> [cls]."""
    n = int(round(dur / step))
    for i in range(n):
        ti = t + i * step
        b.tick(ti, depth_fn(ti), state, counts_fn(ti) if counts_fn else None,
               event=event if i == 0 else None)
        for cls in (dets_fn(ti) if dets_fn else ()):
            b.det(ti + 0.2, cls, conf=0.55)
    return t + n * step


def const(d):
    return lambda t: d


def hockey_stop_dive(b=None, pattern='stop'):
    """TRANSECT, one trigger (stop or circle pattern), TRANSECT. Returns (builder, facts)."""
    b = b or DiveBuilder('hockey_stop')
    t = b.t0
    krill = lambda ti: {'krill': 2} if int(ti) % 10 == 0 else {}
    t = run_segment(b, t, 300, 'TRANSECT', const(40.0), krill)
    t_trig = t
    t = run_segment(b, t, 20, 'HOCKEY_STOP', const(40.0),
                    lambda ti: {'Apolemia': 1},
                    event='trigger: 3 counts in 60 s >= 3 at 40.0 m',
                    dets_fn=lambda ti: ['Apolemia'] if int(ti) % 5 == 0 else [])
    if pattern == 'stop':
        t = run_segment(b, t, 120, 'STOP_HOLD', const(40.0),
                        event='stop: brake done, hold at 40.0 m')
        end_event = 'stop: hold done, resume transect'
    else:
        t = run_segment(b, t, 300, 'LEG', const(40.0),
                        event='leg start: circle at 40.0 m')
        end_event = 'leg exit: no detections for 60s'
    t_end = t
    t = run_segment(b, t, 200, 'TRANSECT', const(40.0), krill, event=end_event)
    return b, {'t_trig': t_trig, 't_end': t_end, 'krill': 2 * 50, 'apolemia': 20,
               'apolemia_dets': 4}
