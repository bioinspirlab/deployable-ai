#!/usr/bin/env python3
"""
Cut a window out of an LRAUV .nc4 log into a replay CSV for
`tools/sim_frontseat.py --replay`.

The CSV is on a uniform time grid (--rate Hz). Each value is the last logged
sample at or before the row time (zero-order hold; the servo angles are logged
on change, so interpolating them would invent values). A cell is blank before a
variable's first sample.

Columns (units):
    t                        epoch s (3 decimals)
    depth                    meter
    latitude, longitude      degree   (the .nc4 stores radians; the frontseat
                                       publishes degrees on the LCM bus)
    platform_rudder_angle    radian
    platform_elevator_angle  radian

Leading '#' lines record the source file, its sha256, the window and the units.

Samples with a non-finite time are dropped (a note goes to stderr). A non-finite
value is written as a blank cell. A window with no overlap with the depth
samples is an error (exit 2); a partial overlap gives a warning.
--duration 0 writes a single row (a snapshot at the window start).

    python3 tools/nc4_to_replay.py LOG.nc4 -o out.csv --rate 2 \\
        --start 2026-11-06T01:14:00Z --end 2026-11-06T01:29:00Z

Dev box only (needs h5py and numpy). The vehicle side reads the CSV with the
stdlib csv module.
"""
import argparse
import datetime
import hashlib
import math
import os
import sys

import h5py
import numpy as np

# (name in the nc4 and the CSV, CSV unit, convert radians -> degrees)
VARIABLES = (
    ('depth', 'meter', False),
    ('latitude', 'degree', True),
    ('longitude', 'degree', True),
    ('platform_rudder_angle', 'radian', False),
    ('platform_elevator_angle', 'radian', False),
)
FORMATS = {
    'depth': '{:.4f}',
    'latitude': '{:.8f}',
    'longitude': '{:.8f}',
    'platform_rudder_angle': '{:.6f}',
    'platform_elevator_angle': '{:.6f}',
}
GRID_VARIABLE = 'depth'  # default window = first..last sample of this variable


def parse_iso(text):
    """ISO-8601 time -> epoch s. A trailing 'Z' or no zone means UTC."""
    s = text.strip()
    if s.endswith('Z') or s.endswith('z'):
        s = s[:-1] + '+00:00'
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def iso(epoch):
    dt = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.') + '{:03d}Z'.format(dt.microsecond // 1000)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def load_series(path):
    """{name: (time epoch s, value)} for every VARIABLES entry, units as in the CSV."""
    series = {}
    with h5py.File(path, 'r') as f:
        for name, _unit, to_deg in VARIABLES:
            if name not in f or name + '_time' not in f:
                raise KeyError('{}: no {!r} / {!r} dataset'.format(path, name, name + '_time'))
            t = np.asarray(f[name + '_time'][:], dtype=np.float64)
            v = np.asarray(f[name][:], dtype=np.float64)
            if t.shape != v.shape:
                raise ValueError('{}: {} has {} values but {} times'.format(
                    path, name, v.size, t.size))
            finite = np.isfinite(t)
            if not finite.all():
                print('note: {}: dropped {} non-finite {}_time samples'.format(
                    os.path.basename(path), int((~finite).sum()), name), file=sys.stderr)
                t, v = t[finite], v[finite]
            order = np.argsort(t, kind='stable')
            t, v = t[order], v[order]
            if to_deg:
                v = np.degrees(v)
            series[name] = (t, v)
    return series


def grid_ms(start, end, rate):
    """Integer-millisecond grid from start to end inclusive at `rate` Hz."""
    start_ms = int(math.ceil(start * 1000.0 - 1e-6))
    end_ms = int(math.floor(end * 1000.0 + 1e-6))
    if end_ms < start_ms:
        return np.zeros(0, dtype=np.int64)
    n = int(math.floor((end_ms - start_ms) * rate / 1000.0 + 1e-9)) + 1
    steps = np.rint(np.arange(n) * (1000.0 / rate)).astype(np.int64)
    return start_ms + steps[start_ms + steps <= end_ms]


def hold(t_src, v_src, t_grid):
    """Zero-order hold: last sample at or before each grid time; NaN before the first."""
    idx = np.searchsorted(t_src, t_grid, side='right') - 1
    out = np.full(t_grid.shape, np.nan)
    ok = idx >= 0
    out[ok] = v_src[idx[ok]]
    return out


def resolve_window(args, series):
    t_ref, _ = series[GRID_VARIABLE]
    if t_ref.size == 0:
        raise ValueError('no {} samples in the log'.format(GRID_VARIABLE))
    first, last = float(t_ref[0]), float(t_ref[-1])
    if args.start is not None:
        start = parse_iso(args.start)
    else:
        start = first + (args.start_offset or 0.0)
    if args.end is not None:
        end = parse_iso(args.end)
    elif args.duration is not None:
        end = start + args.duration
    else:
        end = last
    return start, end, first, last


def write_csv(path, src_path, src_sha, rate, t_ms, columns):
    t = t_ms / 1000.0
    names = [v[0] for v in VARIABLES]
    with open(path, 'w', newline='') as f:
        f.write('# source: {}\n'.format(os.path.basename(src_path)))
        f.write('# sha256: {}\n'.format(src_sha))
        f.write('# window: {} to {} ({:.3f} s, {} rows at {:g} Hz)\n'.format(
            iso(t[0]), iso(t[-1]), t[-1] - t[0], t.size, rate))
        f.write('# units: t=epoch s, ' + ', '.join(
            '{}={}'.format(n, u) for n, u, _ in VARIABLES) + '\n')
        f.write('# values: last sample at or before t (zero-order hold); '
                'blank before the first sample\n')
        f.write(','.join(['t'] + names) + '\n')
        for i in range(t.size):
            cells = ['{:d}.{:03d}'.format(int(t_ms[i] // 1000), int(t_ms[i] % 1000))]
            for n in names:
                v = columns[n][i]
                cells.append(FORMATS[n].format(v) if math.isfinite(v) else '')
            f.write(','.join(cells) + '\n')


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('nc4', help='LRAUV .nc4 log (HDF5).')
    p.add_argument('-o', '--out', required=True, help='output CSV path.')
    p.add_argument('--rate', type=float, default=2.0, help='grid rate in Hz (default 2).')
    g = p.add_mutually_exclusive_group()
    g.add_argument('--start', help='window start, ISO-8601 (UTC if no zone).')
    g.add_argument('--start-offset', type=float,
                   help='window start in s after the first depth sample.')
    h = p.add_mutually_exclusive_group()
    h.add_argument('--end', help='window end, ISO-8601 (UTC if no zone).')
    h.add_argument('--duration', type=float,
                   help='window length in s (0 = one row, a snapshot).')
    args = p.parse_args(argv)
    if not (0.0 < args.rate <= 1000.0):
        p.error('--rate must be in (0, 1000]')
    for opt, val in (('--start-offset', args.start_offset), ('--duration', args.duration)):
        if val is not None and not math.isfinite(val):
            p.error('{} must be finite, got {}'.format(opt, val))
    return args, p


def main(argv=None):
    args, parser = parse_args(argv)
    series = load_series(args.nc4)
    start, end, first, last = resolve_window(args, series)
    t_ms = grid_ms(start, end, args.rate)
    if t_ms.size == 0:
        parser.error('empty window: {} to {}'.format(iso(start), iso(end)))
    if t_ms[-1] / 1000.0 < first or t_ms[0] / 1000.0 > last:
        parser.error('window {} to {} has no overlap with the depth samples {} to {}'
                     .format(iso(start), iso(end), iso(first), iso(last)))
    if start < first or end > last:
        print('warning: window {} to {} goes past the depth samples {} to {}; '
              'values outside are held or blank'.format(iso(start), iso(end),
                                                        iso(first), iso(last)),
              file=sys.stderr)
    t_grid = t_ms / 1000.0
    columns = {n: hold(series[n][0], series[n][1], t_grid) for n, _, _ in VARIABLES}
    write_csv(args.out, args.nc4, sha256_of(args.nc4), args.rate, t_ms, columns)
    print('wrote {} rows ({} to {}) to {}'.format(
        t_ms.size, iso(t_grid[0]), iso(t_grid[-1]), args.out))
    return 0


if __name__ == '__main__':
    sys.exit(main())
