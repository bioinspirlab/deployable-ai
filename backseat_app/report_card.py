"""Mission report card: one small PNG and one short text file from a dive CSV.

Usage:
    python -m backseat_app.report_card <dive.csv> -o <dir>
        [--status in-progress|final|final-restart] [--final]
        [--latest auto|deep|own|always|never]

Writes <dir>/<csv stem>.png and <dir>/<csv stem>.txt. It also writes
<dir>/latest.png and <dir>/latest.txt for a real dive (deeper than DEEP_M for
SURFACE_HOLD_S of CSV time), so a surface session never replaces the card of
the last mission. --latest auto: only if the CSV name does not sort before the
current latest.* source; deep: any real dive (the watcher uses it for the
dive.csv link target, the newest CSV whatever the clock); own: only if latest.*
already comes from this CSV. The text card names the CSV and its size in bytes
('Log file: <name> (<n> bytes)'): the watcher treats a card as fresh while the
CSV has that size. Each file is
written to a temporary file in <dir>, flushed to disk, and then renamed, so a
power cut never leaves a broken file. A symlink argument (dive.csv) is followed:
the per-dive names use the real file. The newest MAX_STEM_CARDS per-dive cards
are kept.

The card is for operators on shore: which species the camera saw, which target
detections triggered a behaviour, what the vehicle did, and a depth plot.

This module reads the CSV columns by name (schema 2 and 3). It must not import
the backseat app, LCM or dive_log: report_card_watcher runs it in a child
process beside the backseat, and a fault here must stay here. Python 3.8,
standard library + numpy + matplotlib (no pandas on the vehicle).
"""
import argparse
import collections
from array import array
import csv
import glob
import io
import math
import os
import sys
import re
import tempfile
import time
from datetime import datetime, timezone

import matplotlib
matplotlib.use('Agg')            # before any pyplot/backend import
import numpy as np               # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg   # noqa: E402
from matplotlib.collections import LineCollection             # noqa: E402
from matplotlib.colors import to_rgb                          # noqa: E402
from matplotlib.dates import AutoDateLocator, num2date   # noqa: E402
from matplotlib.ticker import Formatter, FuncFormatter, MaxNLocator   # noqa: E402
from matplotlib.figure import Figure                          # noqa: E402

# Copies of dive_log.COLUMNS (a test checks them against dive_log).
SCHEMA2_COLUMNS = (
    'row_type', 'utc', 't', 'fs_t', 'depth', 'lat', 'lon', 'state', 'target_count',
    'smoothed_signal', 'published', 'go_down', 'speed_cmd', 'rudder_cmd', 'rudder_preset',
    'in_leg', 'leg_depth', 'circle_min', 'circle_max', 'band_min', 'band_max', 'rudder_angle',
    'elevator_angle', 'class', 'conf', 'frame_utime', 'det_seq', 'x0', 'y0', 'x1', 'y1', 'event',
)
SCHEMA3_COLUMNS = SCHEMA2_COLUMNS[:9] + ('counts',) + SCHEMA2_COLUMNS[9:]

# States in which a strategy searches. Any other state is a triggered behaviour.
SEARCH_STATES = frozenset(('TRANSECT', 'YOYO_ASCENDING', 'YOYO_DESCENDING'))
STRATEGY_SEARCH = {
    'hockey_stop': frozenset(('TRANSECT',)),
    'circle_hotspot': frozenset(('YOYO_ASCENDING', 'YOYO_DESCENDING')),
    'expanding_donut': frozenset(('YOYO_ASCENDING', 'YOYO_DESCENDING')),
    'adaptive_yoyo': frozenset(('YOYO_ASCENDING', 'YOYO_DESCENDING')),
}
STATE_LABELS = {
    'TRANSECT': 'searching (transect)',
    'YOYO_DESCENDING': 'searching (yo-yo down)',
    'YOYO_ASCENDING': 'searching (yo-yo up)',
    'HOCKEY_STOP': 'hockey stop',
    'STOP_HOLD': 'stop and hold',
    'LEG': 'leg',
    'CIRCLE': 'circle',
    'SPIRAL': 'expanding spiral',
}
STATE_COLORS = {
    'TRANSECT': '#4C72B0', 'YOYO_DESCENDING': '#4C72B0', 'YOYO_ASCENDING': '#7FA8D9',
    'HOCKEY_STOP': '#DD8452', 'STOP_HOLD': '#C44E52', 'LEG': '#8172B3',
    'CIRCLE': '#8172B3', 'SPIRAL': '#55A868',
}
OTHER_STATE_COLOR = '#999999'
CLASS_COLORS = ('#D62728', '#2CA02C', '#9467BD', '#FF7F0E', '#17BECF', '#E377C2',
                '#8C564B', '#BCBD22')
TARGET_BAR = '#E8590C'
OTHER_BAR = '#9AA5B1'
OTHER_SPLIT_BAR = '#5F6B7A'     # behaviour part of the other species (searching: lighter)

DEEP_M = 10.0               # a surfacing counts only after this; a "real dive" goes deeper
SURFACE_HOLD_S = 30.0       # s under surface_depth_m (CSV time) = surfaced (watcher rule)
MAX_STEM_CARDS = 200        # newest <stem>.png/.txt pairs kept
LATEST_MODES = ('auto', 'deep', 'own', 'always', 'never')
STATUS_LABELS = collections.OrderedDict((
    ('in-progress', 'IN PROGRESS'),
    ('final', 'FINAL'),                                     # written at a clean stop
    ('final-restart', 'FINAL (completed after restart)'),   # finished later from the CSV
))
MAX_LINE_POINTS = 1500      # depth line points after downsampling (the axes is ~900 px)
MAX_TRACK_POINTS = 2000
MAX_TABLE_ROWS = 8
MAX_OTHER_BARS = 8          # other (non-target) species bars on the card
TEXT_LIMIT = 2000           # bytes
STALE_TMP_S = 600.0
_UTC = timezone.utc
_AT_DEPTH = re.compile(r' at -?[0-9.]+ m$')    # the table has its own depth column


# ---------------------------------------------------------------- helpers
def _num(s):
    """Text -> finite float, else None."""
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _iso(t, fmt='%Y-%m-%d %H:%M UTC'):
    try:
        return datetime.fromtimestamp(t, _UTC).strftime(fmt)
    except (OverflowError, OSError, ValueError, TypeError):
        return '?'


def fmt_duration(s):
    if s is None or not math.isfinite(s):
        return '?'
    s = int(round(max(s, 0)))
    if s < 60:
        return '%d s' % s
    if s < 3600:
        m, sec = divmod(s, 60)
        return '%d min %d s' % (m, sec) if sec else '%d min' % m
    h, rem = divmod(s, 3600)
    return '%d h %d min' % (h, rem // 60)


def _short(s, n):
    s = str(s)
    return s if len(s) <= n else s[:n - 1] + '~'


def parse_counts(cell):
    """'name:count|name:count' -> [(name, count)]. Bad items are skipped."""
    out = []
    if not cell:
        return out
    for item in cell.split('|'):
        name, sep, n = item.rpartition(':')
        name = name.strip()
        v = _num(n.strip()) if sep else None
        if name and v is not None and v > 0:
            out.append((name, int(round(v))))
    return out


def is_state_change(text):
    parts = text.split(' -> ')
    return len(parts) == 2 and all(p and ' ' not in p for p in parts)


def _exit_reason(part):
    """Strategy event text -> plain reason a behaviour ended, else None."""
    for prefix in ('leg exit:', 'circle exit:', 'spiral exit:'):
        if part.startswith(prefix):
            return part[len(prefix):].strip() or prefix[:-1]
    if part.startswith('stop: hold done'):
        return 'hold time done'
    return None


def infer_strategy(states, flips):
    if states & {'TRANSECT', 'HOCKEY_STOP', 'STOP_HOLD', 'LEG'}:
        return 'hockey_stop'
    if 'SPIRAL' in states:
        return 'expanding_donut'
    if 'CIRCLE' in states:
        return 'circle_hotspot'
    if flips:
        return 'adaptive_yoyo'
    return 'unknown'


# ---------------------------------------------------------------- parsing
def _complete_lines(f, state):
    """Lines of a text file opened with newline='\n', without the newline. A last
    line without a newline is dropped (the writer is still writing it, or the power
    went off); state['partial'] tells. Streams: never holds the whole file."""
    for line in f:
        if not line.endswith('\n'):
            state['partial'] = True
            return
        yield line[:-2] if line.endswith('\r\n') else line[:-1]


def _parse_line(line):
    """One CSV row, or None for a bad line. A line with a NUL or an odd number of
    quotes is bad. dive_log writes one row per line (no newline in a field)."""
    if '\x00' in line or line.count('"') % 2:
        return None
    try:
        return next(csv.reader([line], strict=False))
    except (csv.Error, StopIteration):
        return None


def summarize(path, surface_depth_m=2.0):
    """Parse a dive CSV into the summary dict that the PNG and the text use.
    Rows are used in file order (one writer thread; the wall clock can step).
    Only the needed fields are kept, in compact arrays."""
    meta = {}
    state = {'partial': False}
    n_bad = 0
    columns = None
    col = None
    ncol = 0
    first_rows = []         # rows read before the columns are known (no column row)
    tick_t, tick_d, track_lat, track_lon = array('d'), array('d'), array('d'), array('d')
    tick_s = []
    det_t, det_d, det_lat, det_lon = array('d'), array('d'), array('d'), array('d')
    det_c = []
    intern = {}
    totals = collections.Counter()
    # Searching vs behaviour, by the state on the row itself (not the episode
    # table: the row state is what the strategy did when the frame was counted).
    totals_beh = collections.Counter()
    det_beh = collections.Counter()
    det_counts = collections.Counter()
    triggers, episodes, surfacings = [], [], []
    flips = {'total': 0, 'signal': 0, 'limit': 0}
    states_seen = set()
    n_events = 0
    n_rows = 0
    first_t = last_t = None
    max_depth = None
    deep_state = {'since': None, 'deep': False}
    mission_targets = None
    mission_strategy = None
    latched_strategy = None     # the last 'mission: <name> (id N)' event
    sv = {'cur': None, 'just_closed': None, 'pending': None, 'armed': False, 'tick_state': '',
          'ticked': False,
          'below': None, 'last_depth': None}

    def handle(r):
        nonlocal n_bad, n_events, n_rows, first_t, last_t, max_depth
        nonlocal mission_targets, mission_strategy, latched_strategy
        if len(r) != ncol:
            n_bad += 1
            return
        rt = r[i_rt]
        t = _num(r[i_t])
        if rt not in ('tick', 'det', 'event') or t is None:
            n_bad += 1
            return
        depth = _num(r[i_depth]) if i_depth is not None else None
        if rt == 'event':
            text = r[i_event].strip() if i_event is not None else ''
            if not text:
                n_bad += 1
                return
        elif depth is None:
            n_bad += 1
            return
        n_rows += 1
        if first_t is None:
            first_t = t
        last_t = t
        lat = _num(r[i_lat]) if i_lat is not None else None
        lon = _num(r[i_lon]) if i_lon is not None else None
        fix = lat is not None and lon is not None and (lat != 0 or lon != 0)
        if rt == 'tick':
            st = r[i_state].strip() if i_state is not None else ''
            st = intern.setdefault(st, st)
            tick_t.append(t)
            tick_d.append(depth)
            tick_s.append(st)
            sv['last_depth'] = depth
            if max_depth is None or depth > max_depth:
                max_depth = depth
            # A real dive: deeper than DEEP_M for SURFACE_HOLD_S of CSV time.
            if depth > DEEP_M:
                if deep_state['since'] is None:
                    deep_state['since'] = t
                if t - deep_state['since'] >= SURFACE_HOLD_S:
                    deep_state['deep'] = True
            else:
                deep_state['since'] = None
            if fix:
                track_lat.append(lat)
                track_lon.append(lon)
            # A tick's counts are the detections since the previous tick, so they
            # accrued in the PREVIOUS tick's state. The tick's own state is the state
            # after this tick's strategy update: on a trigger tick it already says
            # HOCKEY_STOP, but the detections that caused the trigger were seen while
            # searching (their det rows, written on arrival, say TRANSECT). The first
            # tick of the file has no previous tick: it uses its own state.
            # A behaviour: any non-empty state outside SEARCH_STATES, the same rule the
            # behaviour table uses for episodes, so a new behaviour state of a future
            # strategy lands in both. Only an empty state counts as searching (no
            # strategy state to say otherwise).
            acc = sv['tick_state'] if sv['ticked'] else st
            sv['tick_state'] = st
            sv['ticked'] = True
            beh = bool(acc) and acc not in SEARCH_STATES
            if i_counts is not None and r[i_counts]:
                for name, n in parse_counts(r[i_counts]):
                    name = intern.setdefault(name, name)
                    totals[name] += n
                    if beh:
                        totals_beh[name] += n
            # Surfacing: the same rule as the watcher.
            if depth > DEEP_M:
                sv['armed'] = True
                sv['below'] = None
            elif sv['armed'] and depth < surface_depth_m:
                if sv['below'] is None:
                    sv['below'] = t
                if t - sv['below'] >= SURFACE_HOLD_S:
                    surfacings.append({'t': sv['below']})
                    sv['armed'] = False
                    sv['below'] = None
            else:
                sv['below'] = None
            sv['just_closed'] = None
            if not st:
                return
            states_seen.add(st)
            cur = sv['cur']
            if st not in SEARCH_STATES:
                if cur is None:
                    cur = {'start_t': t, 'end_t': None, 'last_t': t, 'depth': depth,
                           'trigger': None, 'states': [st], 'leg_pattern': None,
                           'exit_raw': None, 'ongoing': True}
                    episodes.append(cur)
                    sv['cur'] = cur
                    pend = sv['pending']
                    if pend is not None:
                        cur['trigger'] = pend['text']
                        pend['episode'] = len(episodes) - 1
                        sv['pending'] = None
                elif cur['states'][-1] != st:
                    cur['states'].append(st)
                cur['last_t'] = t
            elif cur is not None:
                cur['end_t'] = t
                cur['ongoing'] = False
                sv['just_closed'], sv['cur'] = cur, None
        elif rt == 'det':
            cls = r[i_cls].strip() if i_cls is not None else ''
            cls = intern.setdefault(cls or '?', cls or '?')
            det_counts[cls] += 1
            # The backseat writes the state of the latest tick on each det row
            # (processing._dive_vehicle); an empty one takes the latest tick's state.
            dst = (r[i_state].strip() if i_state is not None else '') or sv['tick_state']
            if dst and dst not in SEARCH_STATES:
                det_beh[cls] += 1
            det_t.append(t)
            det_d.append(depth)
            det_c.append(cls)
            det_lat.append(lat if fix else float('nan'))
            det_lon.append(lon if fix else float('nan'))
        else:
            n_events += 1
            if text.startswith('mission:'):
                parts = [x.strip() for x in text.split('; ')]
                name = parts[0][len('mission:'):].strip().split(' ')[0]
                if name:
                    mission_strategy = name
                    if ' (id ' in parts[0]:
                        latched_strategy = name
                for x in parts[1:]:
                    if x.startswith('targets:'):
                        v = x[len('targets:'):].strip()
                        mission_targets = [] if v in ('', 'all') else v.split('|')
                return
            if is_state_change(text):
                return
            ev_depth = depth if depth is not None else sv['last_depth']
            cur = sv['cur']
            for x in (y.strip() for y in text.split('; ')):
                if x.startswith('trigger dropped'):
                    if sv['pending'] is not None:
                        sv['pending']['dropped'] = True
                        sv['pending'] = None
                elif x.startswith('trigger:'):
                    tr = {'t': t, 'depth': ev_depth, 'text': x[len('trigger:'):].strip(),
                          'dropped': False, 'episode': None,
                          'lat': lat if fix else None, 'lon': lon if fix else None}
                    triggers.append(tr)
                    if cur is not None:
                        if cur['trigger'] is None:
                            cur['trigger'] = tr['text']
                            tr['episode'] = len(episodes) - 1
                    else:
                        sv['pending'] = tr
                elif x.startswith('flip to'):
                    flips['total'] += 1
                    flips['signal' if 'signal edge' in x else 'limit'] += 1
                elif x.startswith('leg start:') and cur is not None:
                    words = x[len('leg start:'):].split()
                    cur['leg_pattern'] = words[0] if words else None
                else:
                    reason = _exit_reason(x)
                    if reason is not None:
                        ep = sv['just_closed'] if sv['just_closed'] is not None else cur
                        if ep is not None and ep['exit_raw'] is None:
                            ep['exit_raw'] = reason

    def set_columns(names):
        nonlocal columns, col, ncol, i_rt, i_t, i_depth, i_lat, i_lon, i_state
        nonlocal i_cls, i_event, i_counts
        columns = tuple(c.strip() for c in names)
        col = {c: k for k, c in enumerate(columns)}
        ncol = len(columns)
        i_rt, i_t = col.get('row_type'), col.get('t')
        i_depth, i_lat, i_lon = col.get('depth'), col.get('lat'), col.get('lon')
        i_state, i_cls = col.get('state'), col.get('class')
        i_event, i_counts = col.get('event'), col.get('counts')
        if i_rt is None or i_t is None:
            raise ValueError('no row_type/t column')

    i_rt = i_t = i_depth = i_lat = i_lon = i_state = i_cls = i_event = i_counts = None
    with open(path, 'r', encoding='utf-8', errors='replace', newline='\n') as f:
        # The size the card is built from (the card is fresh while the CSV has it).
        csv_bytes = os.fstat(f.fileno()).st_size
        in_meta = True
        for line in _complete_lines(f, state):
            if in_meta:
                if not line.strip():
                    continue
                if line.startswith('#'):
                    key, sep, val = line[1:].partition(':')
                    if sep and key.strip():
                        meta[key.strip()] = val.strip()
                    continue
                in_meta = False
            if not line.strip():
                continue
            r = _parse_line(line)
            if r is None:
                n_bad += 1
                continue
            if columns is None:
                if r and r[0] == 'row_type':
                    set_columns(r)
                    continue
                if meta.get('columns'):
                    set_columns(meta['columns'].split(','))
                else:
                    # No column row: guess the schema from the first rows' field count.
                    first_rows.append(r)
                    if len(first_rows) < 50:
                        continue
                    n = collections.Counter(len(x) for x in first_rows).most_common(1)[0][0]
                    set_columns(SCHEMA2_COLUMNS if n == len(SCHEMA2_COLUMNS) else SCHEMA3_COLUMNS)
                    for x in first_rows:
                        handle(x)
                    first_rows = []
                    continue
            handle(r)
    if columns is None:
        if first_rows:
            n = collections.Counter(len(x) for x in first_rows).most_common(1)[0][0]
            set_columns(SCHEMA2_COLUMNS if n == len(SCHEMA2_COLUMNS) else SCHEMA3_COLUMNS)
            for x in first_rows:
                handle(x)
        else:
            set_columns(meta['columns'].split(',') if meta.get('columns') else SCHEMA3_COLUMNS)

    for ep in episodes:
        end = ep['end_t'] if ep['end_t'] is not None else last_t
        ep['duration_s'] = end - ep['start_t']
        labels = []
        for st in ep['states']:
            lab = STATE_LABELS.get(st, st.lower())
            if st == 'LEG' and ep['leg_pattern']:
                lab = '%s leg' % ep['leg_pattern']
            if not labels or labels[-1] != lab:
                labels.append(lab)
        ep['behaviour'] = ' -> '.join(labels)
        ep['exit'] = 'still running' if ep['ongoing'] else (ep['exit_raw'] or 'back to search')
        if ep['trigger'] is None:
            ep['trigger'] = '(no trigger logged)'

    # The header is written once. Without a latch in the first 60 s it has the
    # YAML default (latched: false); a later latch is only a mission event row.
    # The rows before that latch are the default strategy searching (yo-yo
    # states are in SEARCH_STATES), so they add no behaviour.
    if meta.get('latched') == 'false' and latched_strategy:
        strategy = latched_strategy
    else:
        strategy = (meta.get('strategy') or mission_strategy
                    or infer_strategy(states_seen, flips['total']))
    if mission_targets:
        targets = list(mission_targets)
    elif meta.get('targets'):
        targets = [x.strip() for x in meta['targets'].split('|') if x.strip()]
    else:
        targets = [c for c, _ in det_counts.most_common()]
    counts_available = 'counts' in col
    species = collections.OrderedDict()
    source = totals if counts_available else det_counts
    for tg in targets:
        species[tg] = source.get(tg, 0)
    for name, n in sorted(source.items(), key=lambda kv: (-kv[1], kv[0])):
        if name not in species:
            species[name] = n
    source_beh = totals_beh if counts_available else det_beh
    # name -> (searching, behaviour); searching + behaviour = the total.
    species_split = collections.OrderedDict(
        (name, (n - source_beh.get(name, 0), source_beh.get(name, 0)))
        for name, n in species.items())
    det_split = {name: (n - det_beh.get(name, 0), det_beh.get(name, 0))
                 for name, n in det_counts.items()}
    dd = np.frombuffer(det_d, dtype=float) if len(det_d) else np.zeros(0)
    return {
        'path': path,
        'stem': os.path.splitext(os.path.basename(path))[0],
        'meta': meta,
        'schema': meta.get('schema', '3' if counts_available else '2'),
        'strategy': strategy,
        'deployment': meta.get('deployment', ''),
        'targets': targets,
        'conf': meta.get('conf_threshold', ''),
        'model': os.path.basename(meta.get('model', '')),
        'git_sha': meta.get('git_sha', ''),
        'start_utc': meta.get('start_utc', '') or (_iso(first_t, '%Y-%m-%dT%H:%M:%SZ') if n_rows else ''),
        'first_t': first_t,
        'last_t': last_t,
        'duration_s': (last_t - first_t) if n_rows else None,
        'max_depth': max_depth,
        'deep': deep_state['deep'],
        'csv_bytes': csv_bytes,
        'n_rows': n_rows,
        'n_ticks': len(tick_t),
        'n_dets': len(det_t),
        'n_events': n_events,
        'n_bad': n_bad,
        'partial_last_line': state['partial'],
        'counts_available': counts_available,
        'species_counts': species,
        'target_det_counts': dict(det_counts),
        'species_split': species_split,
        'det_split': det_split,
        'has_behaviour': bool(episodes),
        'det_depth_range': (float(dd.min()), float(dd.max())) if len(dd) else None,
        'ticks': {'t': np.array(tick_t, dtype=float), 'depth': np.array(tick_d, dtype=float),
                  'state': tick_s},
        'dets': {'t': np.array(det_t, dtype=float), 'depth': np.array(det_d, dtype=float),
                 'cls': det_c, 'lat': np.array(det_lat, dtype=float),
                 'lon': np.array(det_lon, dtype=float)},
        'triggers': triggers,
        'episodes': episodes,
        'flips': flips,
        'surfacings': surfacings,
        'track': {'lat': np.array(track_lat, dtype=float), 'lon': np.array(track_lon, dtype=float)},
        'search_states': set(STRATEGY_SEARCH.get(strategy, SEARCH_STATES)),
        'uses_episodes': strategy != 'adaptive_yoyo',
    }


# ---------------------------------------------------------------- text
def _resolve_status(status, final=None):
    if final is not None:
        status = 'final' if final else 'in-progress'
    if status not in STATUS_LABELS:
        raise ValueError('status must be one of %s' % ', '.join(STATUS_LABELS))
    return status


def _is_final(status):
    return status != 'in-progress'


def _exit_text(ep, status):
    if ep['ongoing'] and _is_final(status):
        return 'log ended during the behaviour'
    return ep['exit']


def _text_lines(s, status, now, max_species, max_episodes):
    L = ['TRITON MISSION REPORT CARD - %s' % STATUS_LABELS[status]]
    L.append('Mission: %s | %s | start %s' % (
        s['deployment'] or '?', s['strategy'] or '?',
        s['start_utc'].replace('T', ' ').replace('Z', ' UTC') or '?'))
    L.append('Log file: %s (%d bytes)' % (os.path.basename(s['path']), s['csv_bytes']))
    if not s['n_rows']:
        L.append('No data yet (no rows in the log). Card made %s.' % _iso(now))
        return L
    L.append('Last data: %s | duration %s | card made %s' % (
        _iso(s['last_t']), fmt_duration(s['duration_s']), _iso(now)))
    L.append('Targets: %s | confidence >= %s' % (
        ', '.join(s['targets']) or 'none', s['conf'] or '?'))
    if s['counts_available']:
        L.append('Detections by species, all species, targets first')
        L.append('(counted per frame: one animal can be counted many times):')
    else:
        L.append('Target detections only; all-species counts unavailable (schema < 3):')
    items = list(s['species_counts'].items())
    tset = set(s['targets'])
    split = s['has_behaviour']
    for name, n in items[:max_species]:
        part = ''
        if split:
            srch, beh = s['species_split'].get(name, (n, 0))
            part = ' (searching %d, behaviour %d)' % (srch, beh)
        L.append('  %s: %d%s%s' % (_short(name, 40), n, part, ' (target)' if name in tset else ''))
    if len(items) > max_species:
        L.append('  (+%d more species)' % (len(items) - max_species))
    if not items:
        L.append('  none yet')
    rng = s['det_depth_range']
    dsplit = ''
    if split and s['n_dets']:
        dbeh = sum(b for _, b in s['det_split'].values())
        dsplit = ' (searching %d, behaviour %d)' % (s['n_dets'] - dbeh, dbeh)
    L.append('Target detections with a depth (det rows): %d%s%s' % (
        s['n_dets'], dsplit, ', at %.1f-%.1f m' % rng if rng else ''))
    if s['uses_episodes']:
        dropped = sum(1 for tr in s['triggers'] if tr['dropped'])
        eps = s['episodes']
        L.append('Triggers: %d | behaviours: %d%s' % (
            len(s['triggers']), len(eps), ' | dropped: %d' % dropped if dropped else ''))
        shown = eps[-max_episodes:] if max_episodes else []
        if len(eps) > len(shown):
            L.append('  (%d earlier behaviours not shown)' % (len(eps) - len(shown)))
        first = len(eps) - len(shown) + 1
        for k, ep in enumerate(shown):
            L.append('  %d. %s at %.1f m: %s, %s, ended: %s' % (
                first + k, _iso(ep['start_t'], '%H:%M UTC'), ep['depth'], ep['behaviour'],
                fmt_duration(ep['duration_s']), _short(_exit_text(ep, status), 40)))
    else:
        f = s['flips']
        L.append('Adaptive yo-yo (no triggered behaviours). Direction flips: %d '
                 '(%d signal edge, %d depth limit)' % (f['total'], f['signal'], f['limit']))
    L.append('Surfacings: %d' % len(s['surfacings']))
    return L


def render_text(s, status='in-progress', now=None, final=None):
    """The short text card (under TEXT_LIMIT bytes)."""
    status = _resolve_status(status, final)
    now = time.time() if now is None else now
    for caps in ((14, 8), (10, 6), (6, 4), (4, 2), (2, 1), (0, 0)):
        txt = '\n'.join(_text_lines(s, status, now, *caps)) + '\n'
        if len(txt.encode('utf-8')) <= TEXT_LIMIT:
            return txt
    b = txt.encode('utf-8')[:TEXT_LIMIT - 20]
    return b.decode('utf-8', 'ignore').rsplit('\n', 1)[0] + '\n(cut)\n'


# ---------------------------------------------------------------- PNG
def _mdate(t):
    """Epoch s -> matplotlib date number (default epoch 1970-01-01)."""
    return np.asarray(t, dtype=float) / 86400.0


class _TimeFormatter(Formatter):
    """UTC tick labels with the precision the tick spacing needs: HH:MM:SS when
    ticks are less than 1 min apart, HH:MM otherwise, with the date when the
    ticks cover more than one day. So the labels never repeat."""

    def _fmt(self, values):
        step = min(abs(b - a) for a, b in zip(values[:-1], values[1:])) if len(values) > 1 else 1.0
        days = {int(math.floor(v)) for v in values}
        if step * 86400.0 < 59.5:
            return '%H:%M:%S'
        if len(days) > 1 and step >= 1.0:
            return '%m-%d'
        return '%m-%d %H:%M' if len(days) > 1 else '%H:%M'

    def format_ticks(self, values):
        values = list(values)
        if not values:
            return []
        f = self._fmt(values)
        return [num2date(v, tz=_UTC).strftime(f) for v in values]

    def __call__(self, x, pos=None):
        return num2date(x, tz=_UTC).strftime('%H:%M:%S')


def _downsample_idx(states, n, max_points):
    if n <= max_points:
        return np.arange(n)
    step = int(math.ceil(n / float(max_points)))
    keep = np.zeros(n, dtype=bool)
    keep[::step] = True
    keep[-1] = True
    st = np.asarray(states, dtype=object)
    change = np.nonzero(st[1:] != st[:-1])[0]
    keep[change] = True
    keep[change + 1] = True
    return np.nonzero(keep)[0]


def _class_colors(s):
    names = list(s['targets']) + sorted(set(s['dets']['cls']) - set(s['targets']))
    return {c: CLASS_COLORS[k % len(CLASS_COLORS)] for k, c in enumerate(names)}


def _draw_header(ax, s, status, now):
    ax.axis('off')
    title = '%s  -  %s' % (s['deployment'] or 'unknown deployment',
                           (s['strategy'] or 'unknown').replace('_', ' '))
    ax.text(0.0, 0.97, title, fontsize=24, fontweight='bold', va='top', transform=ax.transAxes)
    start = s['start_utc'].replace('T', ' ').replace('Z', ' UTC') or '?'
    if s['n_rows']:
        l2 = 'Start %s     Last data %s     Duration %s' % (
            start, _iso(s['last_t']), fmt_duration(s['duration_s']))
    else:
        l2 = 'Start %s     No data yet' % start
    names = _short(', '.join(s['targets']) or 'none', 90)    # keeps the confidence on the line
    l3_tail = '     Confidence >= %s' % (s['conf'] or '?')
    l4 = ('Log %s: %d depth samples, %d target detections with a depth, %d events%s   '
          'Model %s   Code %s   Card made %s' % (
              os.path.basename(s['path']), s['n_ticks'], s['n_dets'], s['n_events'],
              ('   %d bad rows skipped' % s['n_bad']) if s['n_bad'] else '',
              s['model'] or '?', s['git_sha'] or '?', _iso(now)))
    ax.text(0.0, 0.58, l2, fontsize=15, va='top', transform=ax.transAxes)
    t3 = ax.text(0.0, 0.33, 'Targets: ' + names + l3_tail, fontsize=15, va='top',
                 transform=ax.transAxes)
    ax.text(0.0, 0.08, _short(l4, 170), fontsize=11, va='top', color='#444444',
            transform=ax.transAxes)
    color = '#2B8A3E' if _is_final(status) else '#E67700'
    main, _, sub = STATUS_LABELS[status].partition(' (')
    ax.text(1.0, 0.97, main, fontsize=26, fontweight='bold', color='white',
            ha='right', va='top', transform=ax.transAxes,
            bbox=dict(boxstyle='round,pad=0.35', fc=color, ec='none'))
    if sub:
        ax.text(1.0, 0.60, sub.rstrip(')'), fontsize=13, fontweight='bold', color=color,
                ha='right', va='top', transform=ax.transAxes)
    if s['n_rows']:
        if s['uses_episodes']:
            key = 'Triggers %d    Behaviours %d    Surfacings %d' % (
                len(s['triggers']), len(s['episodes']), len(s['surfacings']))
        else:
            key = 'Direction flips %d    Surfacings %d' % (
                s['flips']['total'], len(s['surfacings']))
        k = ax.text(1.0, 0.36, key, fontsize=16, fontweight='bold', ha='right', va='top',
                    transform=ax.transAxes)
        # The targets line shares the row with the key: make it end left of the key.
        # First a smaller font, then cut the target names (the bars list them all).
        r = ax.figure.canvas.get_renderer()
        room = k.get_window_extent(r).x0 - 20

        def too_wide():
            return t3.get_window_extent(r).x1 > room
        while too_wide() and t3.get_fontsize() > 11:
            t3.set_fontsize(t3.get_fontsize() - 1)
        while too_wide() and len(names) > 1:
            names = names[:-1]
            t3.set_text('Targets: %s~%s' % (names, l3_tail))


def _draw_depth(ax, s, ccol):
    tk = s['ticks']
    t, d, st = tk['t'], tk['depth'], tk['state']
    if len(t) == 0:
        ax.text(0.5, 0.5, 'No depth data yet', ha='center', va='center', fontsize=16,
                transform=ax.transAxes)
        return
    idx = _downsample_idx(st, len(t), MAX_LINE_POINTS)
    x, y = _mdate(t[idx]), d[idx]
    sts = [st[k] for k in idx]
    if len(x) > 1:
        pts = np.column_stack([x, y])
        segs = np.stack([pts[:-1], pts[1:]], axis=1)
        cols = [STATE_COLORS.get(v, OTHER_STATE_COLOR) for v in sts[:-1]]
        ax.add_collection(LineCollection(segs, colors=cols, linewidths=2.5))
    else:
        ax.plot(x, y, 'o', color=STATE_COLORS.get(sts[0], OTHER_STATE_COLOR))
    for ep in s['episodes']:
        end = ep['end_t'] if ep['end_t'] is not None else s['last_t']
        ax.axvspan(_mdate(ep['start_t']), _mdate(end), color='#FFD43B', alpha=0.18, lw=0)
    handles = []
    seen = []
    for v in sts:
        if v not in seen:
            seen.append(v)
    labels_done = set()
    for v in seen:
        lab = STATE_LABELS.get(v, v or 'no state')
        if lab in labels_done or (v in ('YOYO_ASCENDING',) and 'YOYO_DESCENDING' in seen):
            continue
        labels_done.add(lab)
        if v == 'YOYO_DESCENDING':
            lab = 'searching (yo-yo)'
        handles.append(ax.plot([], [], color=STATE_COLORS.get(v, OTHER_STATE_COLOR), lw=4,
                               label=lab)[0])
    dets = s['dets']
    cls = np.asarray(dets['cls'], dtype=object)
    for c in _det_classes(s):
        m = cls == c
        handles.append(ax.scatter(_mdate(dets['t'][m]), dets['depth'][m], s=36,
                                  color=ccol.get(c, 'k'), edgecolor='k', linewidth=0.5,
                                  zorder=5, label=c))
    tr = [x_ for x_ in s['triggers'] if x_['depth'] is not None]
    if tr:
        handles.append(ax.scatter(_mdate([x_['t'] for x_ in tr]), [x_['depth'] for x_ in tr],
                                  marker='*', s=300, color='gold', edgecolor='k', zorder=7,
                                  label='trigger'))
    for k, sf in enumerate(s['surfacings']):
        ax.axvline(_mdate(sf['t']), color='#1C7ED6', ls='--', lw=1.5, zorder=3,
                   label='surfaced' if k == 0 else None)
    if s['surfacings']:
        handles.append(ax.plot([], [], color='#1C7ED6', ls='--', lw=1.5, label='surfaced')[0])
    lo, hi = float(np.min(d)), float(np.max(d))
    if s['surfacings']:
        lo = min(lo, 0.0)
    pad = max(2.0, 0.06 * (hi - lo))
    ax.set_ylim(hi + pad, lo - pad)
    x0, x1 = _mdate(t[0]), _mdate(t[-1])
    if x1 <= x0:
        x1 = x0 + 60.0 / 86400.0
    ax.set_xlim(x0, x1)
    # The locator and the formatter adapt to the span (seconds for a short run):
    # the labels never repeat.
    loc = AutoDateLocator(tz=_UTC, minticks=4, maxticks=9)
    ax.xaxis.set_major_locator(loc)
    ax.xaxis.set_major_formatter(_TimeFormatter())
    ax.set_xlabel('time (UTC)', fontsize=13)
    ax.set_ylabel('depth (m)', fontsize=13)
    ax.tick_params(labelsize=12)
    ax.grid(alpha=0.3)
    if handles:
        # Above the plot (it is the panel title): it never hides the data.
        ncol = len(handles) if len(handles) <= 5 else int(math.ceil(len(handles) / 2.0))
        ax.legend(handles=handles, fontsize=11, loc='lower left', bbox_to_anchor=(0.0, 1.0),
                  ncol=ncol, frameon=False, borderaxespad=0.2, handletextpad=0.4,
                  columnspacing=1.2)


def _compact(v):
    """Short count text for an axis: 9999, 12.5k, 175k, 2.5M."""
    v = float(v)
    for div, unit in ((1e6, 'M'), (1e3, 'k')):
        if abs(v) >= (10000 if unit == 'k' else div):
            x = v / div
            return ('%.1f' % x).rstrip('0').rstrip('.') + unit if x < 100 else '%d%s' % (round(x), unit)
    return '%d' % round(v)


def _light(color, f=0.55):
    """The colour mixed with white (fraction f of white)."""
    r, g, b = to_rgb(color)
    return (r + (1 - r) * f, g + (1 - g) * f, b + (1 - b) * f)


def _bars(ax, items, color, bold=False, split=None):
    """Horizontal bars, first item at the top, linear axis, the total on each bar.
    split: [(searching, behaviour)] per item -> stacked bars, searching in a
    lighter shade, behaviour in the full colour."""
    names = [_short(n, 22) for n, _ in items]
    vals = [n for _, n in items]
    y = np.arange(len(items))
    if split is None:
        ax.barh(y, vals, color=color, height=0.72)
    else:
        srch = [a for a, _ in split]
        beh = [b for _, b in split]
        ax.barh(y, srch, color=_light(color), height=0.72, label='while searching')
        ax.barh(y, beh, left=srch, color=color, height=0.72, label='during a behaviour')
    ax.set_yticks(y)
    ax.set_yticklabels(names, fontsize=12)
    ax.invert_yaxis()
    if bold:
        for lab in ax.get_yticklabels():
            lab.set_fontweight('bold')
            lab.set_color(color)
    vmax = max(vals) if vals else 0
    ax.set_xlim(0, max(vmax, 1) * 1.3)       # linear: the printed number is the value
    ax.set_ylim(len(items) - 0.5, -0.5)
    for yy, v in zip(y, vals):
        ax.text(v, yy, ' %d' % v, va='center', fontsize=11)
    ax.xaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda x, pos: _compact(x)))
    ax.tick_params(axis='x', labelsize=10)
    ax.grid(axis='x', alpha=0.3)


def _note(ax, text):
    ax.text(0.5, 0.5, text, ha='center', va='center', fontsize=13, color='#555555',
            transform=ax.transAxes)
    ax.set_xticks([])
    ax.set_yticks([])


def species_panels(s):
    """(target items, other items shown, number of other species not shown)."""
    tset = set(s['targets'])
    targets = [(n, s['species_counts'].get(n, 0)) for n in s['targets']]
    others = [(n, c) for n, c in s['species_counts'].items() if n not in tset and c > 0]
    if not s['counts_available']:
        others = []
    return targets, others[:MAX_OTHER_BARS], max(0, len(others) - MAX_OTHER_BARS)


def _draw_species(ax_t, ax_o, s):
    """Two bar panels with their own linear axes: target species (all of them, also
    the ones not seen) and the other species (top MAX_OTHER_BARS). Targets are not
    hidden next to a common species like krill."""
    targets, others, more = species_panels(s)
    legend_ax = None
    src = '' if s['counts_available'] else ' (det rows)'
    ax_t.set_title('Target species%s' % src, fontsize=15, loc='left', color=TARGET_BAR,
                   fontweight='bold')
    if not targets:
        _note(ax_t, 'No target species set')
    else:
        _bars(ax_t, targets, TARGET_BAR, bold=True, split=_split_of(s, targets))
        legend_ax = ax_t
        if not any(n for _, n in targets):
            ax_t.text(0.98, 0.5, 'none seen', ha='right', va='center', fontsize=13,
                      color=TARGET_BAR, transform=ax_t.transAxes)
    ax_o.set_title('Other species', fontsize=15, loc='left')
    if not s['counts_available']:
        _note(ax_o, 'All-species counts\nunavailable (schema < 3)')
        _split_legend(legend_ax, s)
        return
    if not others:
        _note(ax_o, 'No other species seen')
    else:
        _bars(ax_o, others, OTHER_SPLIT_BAR if s['has_behaviour'] else OTHER_BAR,
              split=_split_of(s, others))
        legend_ax = legend_ax or ax_o
        if more:
            ax_o.text(1.0, 1.02, '+%d more species' % more, ha='right', va='bottom',
                      fontsize=11, transform=ax_o.transAxes)
    ax_o.set_xlabel('detections per frame\n(one animal can be counted many times)',
                    fontsize=11)
    _split_legend(legend_ax, s)


def _split_of(s, items):
    """[(searching, behaviour)] for the bars, or None (no behaviour: plain bars)."""
    if not s['has_behaviour']:
        return None
    return [s['species_split'].get(n, (c, 0)) for n, c in items]


def _split_legend(ax, s):
    """One small legend for the shades, on the first split panel."""
    if ax is None or not s['has_behaviour']:
        return
    ax.legend(fontsize=10, loc='lower right', framealpha=0.9, handlelength=1.2,
              borderpad=0.3, labelspacing=0.2)


def _draw_hist(ax, s, ccol):
    ax.set_title('Where targets were seen', fontsize=15, loc='left')
    if not s['n_dets']:
        ax.text(0.5, 0.5, 'No target\ndetections yet', ha='center', va='center', fontsize=14,
                transform=ax.transAxes)
        ax.set_xticks([])
        ax.set_yticks([])
        return
    depths = s['dets']['depth']
    cls = np.asarray(s['dets']['cls'], dtype=object)
    lo, hi = float(depths.min()), float(depths.max())
    step = 5.0 if hi - lo <= 100 else 10.0
    edges = np.arange(math.floor(lo / step) * step, math.ceil(hi / step) * step + step, step)
    if len(edges) < 2:
        edges = np.array([lo - step / 2, lo + step / 2])
    classes = _det_classes(s)
    width = step * 0.85 / len(classes)
    for k, c in enumerate(classes):
        dd = depths[cls == c]
        h, _ = np.histogram(dd, bins=edges)
        ax.barh(edges[:-1] + step * 0.075 + width * (k + 0.5), h, height=width,
                color=ccol.get(c, 'k'), label='%s (%d)' % (_short(c, 18), len(dd)))
    ax.set_ylim(edges[-1], edges[0])
    ax.set_ylabel('depth (m)', fontsize=13)
    ax.set_xlabel('target detections', fontsize=12)
    ax.tick_params(labelsize=11)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=10, loc='best', framealpha=0.95)


def _draw_table(ax, s, status):
    ax.axis('off')
    if not s['uses_episodes']:
        f = s['flips']
        ax.set_title('What the vehicle did', fontsize=15, loc='left')
        ax.text(0.02, 0.85, 'Adaptive yo-yo: it follows the signal up and down.\n'
                'It has no triggered behaviours.\n\n'
                'Direction flips: %d\n   on a signal edge: %d\n   at a depth limit: %d'
                % (f['total'], f['signal'], f['limit']), fontsize=15, va='top',
                transform=ax.transAxes)
        return
    eps = s['episodes']
    dropped = sum(1 for tr in s['triggers'] if tr['dropped'])
    title = 'Behaviours triggered: %d' % len(eps)
    if len(eps) > MAX_TABLE_ROWS:
        title += ' (last %d shown)' % MAX_TABLE_ROWS
    if dropped:
        title += '   Triggers dropped: %d' % dropped
    ax.set_title(title, fontsize=15, loc='left')
    if not eps:
        ax.text(0.02, 0.8, 'No behaviour triggered yet.\nTriggers: %d' % len(s['triggers']),
                fontsize=15, va='top', transform=ax.transAxes)
        return
    shown = eps[-MAX_TABLE_ROWS:]
    first = len(eps) - len(shown) + 1
    cells = []
    for k, ep in enumerate(shown):
        cells.append([str(first + k), _iso(ep['start_t'], '%H:%M'), '%.1f m' % ep['depth'],
                      _short(_AT_DEPTH.sub('', ep['trigger']), 30),
                      _short(ep['behaviour'].replace(' -> ', ' > '), 34),
                      fmt_duration(ep['duration_s']), _short(_exit_text(ep, status), 22)])
    cols = ['#', 'UTC', 'Depth', 'Trigger', 'Behaviour', 'Lasted', 'Ended because']
    tbl = ax.table(cellText=cells, colLabels=cols, loc='upper left', cellLoc='left',
                   colLoc='left', colWidths=[0.035, 0.065, 0.075, 0.235, 0.31, 0.11, 0.17],
                   bbox=[0.0, max(0.0, 1.0 - 0.115 * (len(cells) + 1)), 1.0,
                         min(1.0, 0.115 * (len(cells) + 1))])
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(10.5)
    for (r, c), cell in tbl.get_celld().items():
        cell.set_edgecolor('#CCCCCC')
        if r == 0:
            cell.set_text_props(fontweight='bold')
            cell.set_facecolor('#E9ECEF')


def _draw_track(ax, s, ccol):
    ax.set_title('Track (GPS)', fontsize=15, loc='left')
    tr = s['track']
    if not len(tr['lat']):
        ax.text(0.5, 0.5, 'No GPS fixes\nin the log', ha='center', va='center', fontsize=14,
                transform=ax.transAxes)
        ax.set_xticks([])
        ax.set_yticks([])
        return
    a = np.column_stack([tr['lat'], tr['lon']])
    if len(a) > MAX_TRACK_POINTS:
        a = a[::int(math.ceil(len(a) / float(MAX_TRACK_POINTS)))]
    ax.plot(a[:, 1], a[:, 0], '-', color='0.45', lw=1.5)
    ax.plot(a[0, 1], a[0, 0], '^', color='#2B8A3E', ms=12, label='start')
    ax.plot(a[-1, 1], a[-1, 0], 's', color='#C92A2A', ms=10, label='last')
    dets = s['dets']
    cls = np.asarray(dets['cls'], dtype=object)
    for c in _det_classes(s):
        m = (cls == c) & np.isfinite(dets['lat'])
        if not m.any():
            continue
        ax.scatter(dets['lon'][m], dets['lat'][m], s=25, color=ccol.get(c, 'k'), edgecolor='k',
                   linewidth=0.4, zorder=5)
    trg = [x for x in s['triggers'] if x['lat'] is not None]
    if trg:
        ax.scatter([x['lon'] for x in trg], [x['lat'] for x in trg], marker='*', s=300,
                   color='gold', edgecolor='k', zorder=7, label='trigger')
    mlat = float(np.mean(a[:, 0]))
    ax.set_aspect(1.0 / max(math.cos(math.radians(mlat)), 0.05), adjustable='datalim')
    ax.ticklabel_format(useOffset=False)
    ax.locator_params(nbins=4)
    ax.tick_params(labelsize=10)
    ax.tick_params(axis='x', labelrotation=30)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=10, loc='best', framealpha=0.85)


def _det_classes(s):
    """Classes in the det rows: targets first (header order), then the rest."""
    present = set(s['dets']['cls'])
    out = [c for c in s['targets'] if c in present]
    return out + sorted(present - set(out))


def render_png_bytes(s, status='in-progress', now=None, final=None):
    """The PNG card (1600 x 1000 px) as bytes."""
    status = _resolve_status(status, final)
    now = time.time() if now is None else now
    fig = Figure(figsize=(16, 10), dpi=100, facecolor='white')
    FigureCanvasAgg(fig)
    outer = fig.add_gridspec(3, 1, height_ratios=[0.16, 0.44, 0.40], left=0.045, right=0.985,
                             top=0.985, bottom=0.05, hspace=0.38)
    _draw_header(fig.add_subplot(outer[0]), s, status, now)
    if not s['n_rows']:
        ax = fig.add_subplot(outer[1:])
        ax.axis('off')
        ax.text(0.5, 0.55, 'No data yet', ha='center', va='center', fontsize=48,
                color='#868E96', transform=ax.transAxes)
        ax.text(0.5, 0.35, 'The dive log %s has no rows yet.' % os.path.basename(s['path']),
                ha='center', va='center', fontsize=18, color='#868E96', transform=ax.transAxes)
    else:
        ccol = _class_colors(s)
        row1 = outer[1].subgridspec(1, 2, width_ratios=[2.15, 1], wspace=0.30)
        row2 = outer[2].subgridspec(1, 3, width_ratios=[2.7, 0.75, 0.8], wspace=0.25)
        _draw_depth(fig.add_subplot(row1[0]), s, ccol)
        n_t, n_o = (len(x) for x in species_panels(s)[:2])
        sp = row1[1].subgridspec(2, 1, hspace=0.55,
                                 height_ratios=[max(n_t, 1) + 1.0, max(n_o, 1) + 2.2])
        _draw_species(fig.add_subplot(sp[0]), fig.add_subplot(sp[1]), s)
        _draw_table(fig.add_subplot(row2[0]), s, status)
        _draw_hist(fig.add_subplot(row2[1]), s, ccol)
        _draw_track(fig.add_subplot(row2[2]), s, ccol)
    fig.canvas.draw()
    rgba = np.asarray(fig.canvas.buffer_rgba())
    return _png_bytes(rgba)


def _png_bytes(rgba):
    """RGBA array -> PNG bytes, as a 256-colour palette image (3-4x smaller;
    the card has flat colours). Plain RGB PNG if Pillow fails."""
    buf = io.BytesIO()
    try:
        from PIL import Image
        img = Image.fromarray(np.ascontiguousarray(rgba[:, :, :3]), 'RGB')
        nodither = getattr(getattr(Image, 'Dither', Image), 'NONE')
        img.quantize(colors=256, dither=nodither).save(buf, format='PNG', optimize=True)
    except Exception:
        import matplotlib.image as mimage
        buf = io.BytesIO()
        mimage.imsave(buf, rgba, format='png')
    return buf.getvalue()


# ---------------------------------------------------------------- output
def _atomic_write(path, data):
    d, name = os.path.split(path)
    fd, tmp = tempfile.mkstemp(prefix='.%s.' % name, suffix='.tmp', dir=d)
    try:
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _clean_stale_tmp(d, stem, now=None):
    """Remove our own temp files (.latest.* and .<stem>.*) left by a killed render."""
    now = time.time() if now is None else now
    for pat in ('.latest.*.tmp', '.%s.*.tmp' % glob.escape(stem)):
        for p in glob.glob(os.path.join(d, pat)):
            try:
                if now - os.path.getmtime(p) > STALE_TMP_S:
                    os.unlink(p)
            except OSError:
                pass


_LOG_LINE = re.compile(r'^Log file: (.*?)(?: \((\d+) bytes\))?$')


def _log_line(path):
    """(log file name, CSV bytes or None) from a text card's 'Log file:' line."""
    try:
        with open(path, errors='replace') as f:
            for line in f:
                if line.startswith('Log file: '):
                    m = _LOG_LINE.match(line.rstrip('\n'))
                    return m.group(1), (int(m.group(2)) if m.group(2) else None)
    except OSError:
        pass
    return None, None


def latest_source(out_dir):
    """The log file name latest.txt was made from, or None."""
    return _log_line(os.path.join(out_dir, 'latest.txt'))[0]


def card_bytes(out_dir, stem):
    """The CSV size <stem>.txt was made from, or None."""
    return _log_line(os.path.join(out_dir, stem + '.txt'))[1]


def card_status(out_dir, stem):
    """Status of <stem>.txt from its first line: a STATUS_LABELS key, or None."""
    try:
        with open(os.path.join(out_dir, stem + '.txt'), errors='replace') as f:
            first = f.readline()
    except OSError:
        return None
    for key in ('final-restart', 'final', 'in-progress'):
        if first.rstrip().endswith(' - ' + STATUS_LABELS[key]):
            return key
    return None


def _cap_stem_cards(out_dir, keep_stems):
    """Keep the newest MAX_STEM_CARDS dive_*.txt/.png pairs, and every stem in keep_stems."""
    cards = []
    for p in glob.glob(os.path.join(out_dir, 'dive_*.txt')):
        try:
            cards.append((os.path.getmtime(p), os.path.basename(p)[:-4]))
        except OSError:
            pass
    cards.sort(reverse=True)
    for _, stem in cards[MAX_STEM_CARDS:]:
        if stem in keep_stems:
            continue
        for ext in ('.txt', '.png'):
            try:
                os.unlink(os.path.join(out_dir, stem + ext))
            except OSError:
                pass


def _should_update_latest(s, out_dir, latest):
    """auto: a real dive whose name does not sort before the current source.
    deep: any real dive, whatever its name (the watcher uses it for the CSV the
    dive.csv link points at: the newest by construction, also with a wrong clock).
    own: only when latest.* already comes from this CSV (refresh its status)."""
    if latest == 'always':
        return True
    src = latest_source(out_dir)
    if latest == 'own':
        return src == os.path.basename(s['path'])
    if latest == 'never' or not s['deep']:
        return False
    if latest == 'deep':
        return True
    # dive_<UTC start>.csv names sort by start time: an older dive never takes over.
    return src is None or os.path.basename(s['path']) >= src


def write_outputs(csv_path, out_dir, status='in-progress', now=None, surface_depth_m=2.0,
                  latest='auto', final=None):
    """Render the card for csv_path and write <stem>.png/.txt (and latest.*, see the
    module docstring) atomically. Everything is rendered in memory first: an
    error leaves the old files. latest: one of LATEST_MODES."""
    status = _resolve_status(status, final)
    if latest not in LATEST_MODES:
        raise ValueError('latest must be one of %s' % ', '.join(LATEST_MODES))
    real = os.path.realpath(csv_path)
    if not os.path.isfile(real):
        raise FileNotFoundError('no dive CSV at %s' % csv_path)
    s = summarize(real, surface_depth_m=surface_depth_m)
    png = render_png_bytes(s, status=status, now=now)
    txt = render_text(s, status=status, now=now).encode('utf-8')
    os.makedirs(out_dir, exist_ok=True)
    stem = s['stem']
    _clean_stale_tmp(out_dir, stem)
    update_latest = _should_update_latest(s, out_dir, latest)
    out = {'stem_png': os.path.join(out_dir, stem + '.png'),
           'stem_txt': os.path.join(out_dir, stem + '.txt'),
           'png': os.path.join(out_dir, 'latest.png') if update_latest else None,
           'txt': os.path.join(out_dir, 'latest.txt') if update_latest else None}
    for key, data in (('stem_png', png), ('stem_txt', txt), ('png', png), ('txt', txt)):
        if out[key] is not None:
            _atomic_write(out[key], data)
    _fsync_dir(out_dir)
    src = latest_source(out_dir)
    _cap_stem_cards(out_dir, {stem} | ({os.path.splitext(src)[0]} if src else set()))
    out['summary'] = s
    out['png_bytes'] = len(png)
    out['txt_bytes'] = len(txt)
    out['latest_updated'] = update_latest
    return out


def main(argv=None):
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    ap = argparse.ArgumentParser(description='Write the mission report card (PNG + text).')
    ap.add_argument('csv', help='dive CSV (or the dive.csv link)')
    ap.add_argument('-o', '--out-dir', default=os.path.join(repo, 'report_card'))
    ap.add_argument('--status', choices=list(STATUS_LABELS), default='in-progress')
    ap.add_argument('--final', action='store_true', help='same as --status final')
    ap.add_argument('--latest', choices=LATEST_MODES, default='auto',
                    help='auto: a real dive (deeper than %g m for %g s) not older by name than '
                         'the current latest.*; deep: any real dive; own: only if latest.* '
                         'comes from this CSV' % (DEEP_M, SURFACE_HOLD_S))
    ap.add_argument('--surface-depth-m', type=float, default=2.0)
    args = ap.parse_args(argv)
    status = 'final' if args.final else args.status
    t0 = time.time()
    try:
        out = write_outputs(args.csv, args.out_dir, status=status, latest=args.latest,
                            surface_depth_m=args.surface_depth_m)
    except FileNotFoundError as e:
        print('report card: %s' % e, file=sys.stderr)
        return 2
    print('report card: %s -> %s (%d KB png, %d B text, %s, latest.* %s) in %.1f s' % (
        os.path.realpath(args.csv), args.out_dir, out['png_bytes'] // 1024, out['txt_bytes'],
        STATUS_LABELS[status], 'updated' if out['latest_updated'] else 'not changed',
        time.time() - t0))
    return 0


if __name__ == '__main__':
    sys.exit(main())
