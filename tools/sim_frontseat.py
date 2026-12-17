#!/usr/bin/env python
"""
Fake frontseat — publishes simulated vehicle state (depth, latitude, longitude)
onto the LCM bus so the backseat app's data requests are satisfied during bench
testing without a real Tethys LRAUV.

The backseat issues data requests on `tethys_data_request` and expects the
frontseat to reply with universal variables on the `Universal` channel as an
`LrauvLcmMessage` (see lrauv/LCM/DataRequest.py channel inference and
backseat_app/processing.py handle_slate_msg). This tool reuses the helper's
LcmPublisher to emit exactly that.

Run on the SAME LCM bus as the app (the bench harness exports LCM_DEFAULT_URL):

    export LCM_DEFAULT_URL='udpm://239.255.76.67:7667?ttl=1'
    PYTHONPATH="$REPO:$REPO/lrauv" python3 tools/sim_frontseat.py

It is launched automatically by scripts/run_bench_test.sh --depth-sim.

Replay mode (--replay CSV) publishes a recorded dive instead of the sine wave:
one message per CSV row with depth (meter), latitude/longitude (degree) and
platform_rudder_angle/platform_elevator_angle (radian), paced by the row times.
Make the CSV with tools/nc4_to_replay.py. On a dev box use an isolated bus:

    export LCM_DEFAULT_URL='udpm://239.255.76.99:7999?ttl=0'
    PYTHONPATH="$REPO:$REPO/lrauv" python3 tools/sim_frontseat.py \\
        --replay replay.csv --speed 1

Replay refuses to start, unless --allow-vehicle-bus is given, when the bus URL
(--lcm-url, else LCM_DEFAULT_URL) is unset, is not a strictly canonical
udpm://A.B.C.D[:PORT] address (decimal, no leading zeros: LCM also accepts hex,
octal and short inet_aton forms that can hide the vehicle group), or is the
vehicle group 239.255.76.67:7667 (any ttl/query). lcm's built-in default is that
group, and multicast loopback would put recorded depth into a live backseat.

Speed and the backseat tick throttle: the backseat rate-limits strategy ticks by
WALL time (strategy_tick_hz, default publish_rate_hz = 1 Hz). At --speed 1 with
2 Hz rows it ticks at ~1 Hz, as on the vehicle. At --speed N > 1 it keeps only
~1 row per N s of recorded time, so the strategy clock jumps. Use --speed 1 for
a faithful strategy run. For a faster smoke test, set strategy_tick_hz to
(speed x publish_rate_hz) in the config copy; the dive CSV rows then follow the
replay rate.

--duration 0 replays a single row (a snapshot at --start-offset).
Exit codes: 0 end of window, 2 bad input or refused bus, 130 Ctrl-C.
"""
import argparse
import csv
import datetime
import math
import os
import re
import sys
import time

# repo root on PYTHONPATH (set by run_bench_test.sh) makes `lrauv.*` importable;
# add it ourselves too so the tool also works when invoked directly
# (lrauv/ goes last: Publisher.py imports `LCM.TethysLcmTypes` from there).
_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, _REPO)
if os.path.join(_REPO, 'lrauv') not in sys.path:
    sys.path.append(os.path.join(_REPO, 'lrauv'))

# Universal variables (no dot in the name) are inferred onto the `Universal`
# channel by lrauv/LCM/DataRequest.py; that is where the frontseat replies.
REPLY_CHANNEL = 'Universal'

# Monterey Bay, roughly off MBARI — a believable starting fix.
HOME_LAT = 36.7969
HOME_LON = -121.8478

# Replay CSV columns that are published, in message order, with their LCM unit.
# Other columns are ignored; lookup is by header name.
REPLAY_UNITS = (
    ('depth', 'meter'),
    ('latitude', 'degree'),
    ('longitude', 'degree'),
    ('platform_rudder_angle', 'radian'),
    ('platform_elevator_angle', 'radian'),
)

# Triton vehicle LCM group (backseat_app.service, app_cfg.yaml lcm_url) and also
# lcm's built-in udpm default. Replay refuses it unless --allow-vehicle-bus.
VEHICLE_BUS = ('239.255.76.67', 7667)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--rate', type=float, default=1.0,
                   help='publish rate in Hz (default: 1.0, matches the backseat).')
    p.add_argument('--depth-min', type=float, default=5.0, help='min sim depth, m.')
    p.add_argument('--depth-max', type=float, default=35.0, help='max sim depth, m.')
    p.add_argument('--period', type=float, default=60.0,
                   help='yo-yo period in seconds for the depth oscillation.')
    p.add_argument('--quiet', action='store_true', help='suppress per-publish log line.')
    r = p.add_argument_group('replay (--replay CSV from tools/nc4_to_replay.py)')
    r.add_argument('--replay', metavar='CSV', default=None,
                   help='replay a recorded dive CSV instead of the sine wave.')
    r.add_argument('--speed', type=float, default=1.0,
                   help='replay pacing factor vs. recorded time (default 1.0).')
    r.add_argument('--start-offset', type=float, default=0.0,
                   help='start this many seconds after the first CSV row.')
    r.add_argument('--duration', type=float, default=None,
                   help='replay only this many seconds of recorded time '
                        '(0 = one row, a snapshot).')
    r.add_argument('--timestamps', choices=('recorded', 'wall'), default='recorded',
                   help='message epochMillisec: the row time (default) or now.')
    r.add_argument('--log-every', type=int, default=60,
                   help='progress line every N rows unless --quiet (default 60).')
    r.add_argument('--allow-vehicle-bus', action='store_true',
                   help='let --replay publish on the vehicle group 239.255.76.67:7667 '
                        'or on a URL that is not canonical udpm://A.B.C.D[:PORT].')
    p.add_argument('--lcm-url', default=None,
                   help='LCM URL (default: the LCM_DEFAULT_URL env var; if that is unset, '
                        "lcm's built-in default, which --replay refuses).")
    return p.parse_args(argv)


# ----------------------------------------------------------------------------
# Bus guard
# ----------------------------------------------------------------------------
def resolve_lcm_url(cli_url, environ=None):
    """--lcm-url if given (even ''), else LCM_DEFAULT_URL, else '' (lcm's default)."""
    if cli_url is not None:
        return cli_url.strip()
    env = os.environ if environ is None else environ
    return (env.get('LCM_DEFAULT_URL') or '').strip()


_OCTET = r'(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])'
_CANONICAL_UDPM = re.compile(
    r'udpm://(?P<host>{o}\.{o}\.{o}\.{o})(?::(?P<port>[1-9][0-9]{{0,4}}))?(?:\?.*)?\Z'
    .format(o=_OCTET), re.DOTALL)


def udpm_group_port(url):
    """
    (group, port) of a strictly canonical udpm:// URL, else None.

    Canonical: lower-case 'udpm://', four dotted decimal octets 0-255 without
    leading zeros, an optional decimal port 1-65535 without a leading zero
    (absent -> lcm's default 7667), then nothing or a '?query'. LCM itself parses
    the host with inet_aton and the port with strtol(.., 0), so it also accepts
    hex, octal and short forms; those are not canonical here.
    """
    m = _CANONICAL_UDPM.match(url)
    if not m:
        return None
    port = int(m.group('port')) if m.group('port') else VEHICLE_BUS[1]
    if not 1 <= port <= 65535:
        return None
    return (m.group('host'), port)


def bus_refusal(url, replay, allow_vehicle_bus=False):
    """Reason to refuse publishing on `url`, or None. Only replay mode is guarded."""
    if not replay:
        return None
    if not url or not url.strip():
        return ('no LCM URL: set --lcm-url or LCM_DEFAULT_URL (an unset URL means '
                "lcm's default {}:{}, the vehicle bus).".format(*VEHICLE_BUS))
    if allow_vehicle_bus:
        return None
    hint = "Use an isolated bus such as 'udpm://239.255.76.99:7999?ttl=0', or pass --allow-vehicle-bus."
    group = udpm_group_port(url)
    if group is None:
        return ('{!r} is not a canonical udpm://A.B.C.D[:PORT] address (decimal, no '
                'leading zeros), so it cannot be checked against the vehicle bus. '
                .format(url) + hint)
    if group == VEHICLE_BUS:
        return '{} is the vehicle bus {}:{}. '.format(url, *VEHICLE_BUS) + hint
    return None


# ----------------------------------------------------------------------------
# Replay
# ----------------------------------------------------------------------------
def read_replay_csv(path):
    """
    Read a replay CSV -> [(t epoch s, [(name, value, unit), ...]), ...].

    '#' lines and empty lines are skipped. Columns are found by header name; a
    't' column and at least one REPLAY_UNITS column are required. Blank or
    non-finite cells are left out of that row. Row times must strictly increase.
    """
    with open(path, newline='') as f:
        numbered = [(i, ln) for i, ln in enumerate(f, start=1)
                    if ln.strip() and not ln.lstrip().startswith('#')]
    if not numbered:
        raise ValueError('{}: no header row'.format(path))
    linenos = [i for i, _ in numbered]
    reader = csv.reader([ln for _, ln in numbered])
    header = [h.strip() for h in next(reader)]
    if 't' not in header:
        raise ValueError("{}: no 't' column in header {}".format(path, header))
    t_idx = header.index('t')
    cols = [(header.index(n), n, u) for n, u in REPLAY_UNITS if n in header]
    if not cols:
        raise ValueError('{}: none of {} in header {}'.format(
            path, [n for n, _ in REPLAY_UNITS], header))

    rows = []
    prev_t = None
    for lineno, cells in zip(linenos[1:], reader):
        if not cells:
            continue
        cell_t = cells[t_idx].strip() if t_idx < len(cells) else ''
        try:
            t = float(cell_t)
        except ValueError:
            t = None
        if t is None or not math.isfinite(t):
            raise ValueError('{}: line {}: t={!r} is not a finite number'.format(
                path, lineno, cell_t))
        if prev_t is not None and not t > prev_t:
            raise ValueError('{}: line {}: t={} does not increase (previous {})'.format(
                path, lineno, cell_t, prev_t))
        prev_t = t
        values = []
        for idx, name, unit in cols:
            cell = cells[idx].strip() if idx < len(cells) else ''
            if not cell:
                continue
            v = float(cell)
            if math.isfinite(v):
                values.append((name, v, unit))
        rows.append((t, values))
    if not rows:
        raise ValueError('{}: no data rows'.format(path))
    return rows


def select_window(rows, start_offset=0.0, duration=None):
    """Rows with start_offset <= t - t_first [<= start_offset + duration]."""
    if not rows:
        return []
    t_first = rows[0][0]
    lo = t_first + (start_offset or 0.0) - 1e-6
    hi = None if duration is None else t_first + (start_offset or 0.0) + duration + 1e-6
    return [r for r in rows if r[0] >= lo and (hi is None or r[0] <= hi)]


def make_lcm_publish(pub, channel=REPLY_CHANNEL):
    """publish(values, epoch_ms) through an LcmPublisher onto `channel`."""
    def publish(values, epoch_ms):
        pub.clear_msg()
        for name, value, unit in values:
            pub.add_double(name, float(value), unit)
        pub.timestamp(epoch_ms)
        return pub.publish(channel)
    return publish


def run_replay(rows, publish, speed=1.0, timestamps='recorded',
               clock=time.monotonic, sleep=time.sleep, wall_time=time.time,
               log=print, log_every=0):
    """
    Publish each row at wall offset (t_i - t_first) / speed from the start.

    The schedule is anchored to the first row, so a slow publish does not push
    later rows back. epochMillisec is the row time ('recorded') or now ('wall'),
    bumped by 1 ms when needed so it always strictly increases (the backseat
    dedupes depth by it). Rows with no values are not published.
    Returns the number of messages published.
    """
    if not (math.isfinite(speed) and speed > 0):
        raise ValueError('speed must be finite and > 0, got {}'.format(speed))
    if not rows:
        return 0
    t_first = rows[0][0]
    c0 = clock()
    last_ms = None
    sent = 0
    for i, (t, values) in enumerate(rows):
        delay = c0 + (t - t_first) / speed - clock()
        if delay > 0:
            sleep(delay)
        if not values:
            continue
        if timestamps == 'wall':
            ms = int(wall_time() * 1000)
        else:
            ms = int(round(t * 1000))
        if last_ms is not None and ms <= last_ms:
            ms = last_ms + 1
        publish(values, ms)
        last_ms = ms
        sent += 1
        if log and log_every and (i + 1) % log_every == 0:
            shown = ' '.join('{}={:.6g}'.format(n, v) for n, v, _ in values)
            log('[sim_frontseat] row {}/{} t={} {}'.format(
                i + 1, len(rows), _iso(t), shown))
    return sent


def _iso(epoch):
    dt = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.') + '{:03d}Z'.format(dt.microsecond // 1000)


def replay_main(args, lc, clock=time.monotonic, sleep=time.sleep, wall_time=time.time,
                out=sys.stdout):
    """Replay args.replay onto `lc`. Returns 0 (end of window), 2 (bad input), 130 (Ctrl-C)."""
    def say(text):
        print(text, file=out, flush=True)

    counted = []
    try:
        return _replay_main(args, lc, clock, sleep, wall_time, say, counted)
    except KeyboardInterrupt:
        say('[sim_frontseat] stopped (Ctrl-C) after {} messages.'.format(len(counted)))
        return 130


def _replay_main(args, lc, clock, sleep, wall_time, say, counted):
    from lrauv.LCM.Publisher import LcmPublisher

    if not (math.isfinite(args.speed) and args.speed > 0):
        say('[sim_frontseat] replay: --speed must be finite and > 0, got {}'.format(args.speed))
        return 2
    try:
        rows = select_window(read_replay_csv(args.replay), args.start_offset, args.duration)
    except (OSError, ValueError) as e:
        say('[sim_frontseat] replay: {}'.format(e))
        return 2
    if not rows:
        say('[sim_frontseat] replay: no rows in the window (start-offset {}, duration {})'
            .format(args.start_offset, args.duration))
        return 2

    span = rows[-1][0] - rows[0][0]
    say("[sim_frontseat] replay {}: {} rows, {} to {} ({:.1f} s), speed {:g} "
        "({:.1f} s wall), timestamps {}, channel '{}', bus {}".format(
            args.replay, len(rows), _iso(rows[0][0]), _iso(rows[-1][0]), span,
            args.speed, span / args.speed, args.timestamps, REPLY_CHANNEL,
            getattr(args, 'lcm_url', None) or "(unset: lcm's default)"))
    if args.speed > 1:
        say('[sim_frontseat] warning: the backseat rate-limits strategy ticks by wall time '
            '(strategy_tick_hz, default publish_rate_hz); at speed {:g} it skips rows, so '
            'its strategy clock jumps. Use --speed 1, or set strategy_tick_hz to speed x '
            'publish_rate_hz in the config copy.'.format(args.speed))

    publish = make_lcm_publish(LcmPublisher(lc, source_id=1))

    def counting_publish(values, ms):
        counted.append(ms)
        return publish(values, ms)

    n = run_replay(rows, counting_publish, speed=args.speed, timestamps=args.timestamps,
                   clock=clock, sleep=sleep, wall_time=wall_time,
                   log=None if args.quiet else say, log_every=max(args.log_every, 0))
    say('[sim_frontseat] replay done: {} messages.'.format(n))
    return 0


# ----------------------------------------------------------------------------
# Sine-wave mode (default)
# ----------------------------------------------------------------------------
def sine_main(args, lc):
    from lrauv.LCM.Publisher import LcmPublisher
    pub = LcmPublisher(lc, source_id=1)  # source_id 1: a non-zero "frontseat"

    period = max(args.period, 1e-6)
    mid = 0.5 * (args.depth_min + args.depth_max)
    amp = 0.5 * (args.depth_max - args.depth_min)
    dt = 1.0 / args.rate if args.rate > 0 else 1.0

    print('[sim_frontseat] publishing depth/latitude/longitude on '
          "'{}' at {} Hz. Ctrl-C to stop.".format(REPLY_CHANNEL, args.rate),
          flush=True)

    t0 = time.time()
    try:
        while True:
            elapsed = time.time() - t0
            # depth yo-yo (cosine starts at the surface end of the range)
            depth = mid - amp * math.cos(2.0 * math.pi * elapsed / period)
            # slow drift on the fix so lat/lon are not perfectly static
            lat = HOME_LAT + 1e-4 * math.sin(2.0 * math.pi * elapsed / (period * 5.0))
            lon = HOME_LON + 1e-4 * math.cos(2.0 * math.pi * elapsed / (period * 5.0))

            pub.clear_msg()
            pub.add_double('depth', depth, 'meter')
            pub.add_double('latitude', lat, 'degree')
            pub.add_double('longitude', lon, 'degree')
            pub.publish(REPLY_CHANNEL)

            if not args.quiet:
                print('[sim_frontseat] t={:6.1f}s  depth={:5.1f} m  '
                      'lat={:.6f}  lon={:.6f}'.format(elapsed, depth, lat, lon),
                      flush=True)

            time.sleep(dt)
    except KeyboardInterrupt:
        print('\n[sim_frontseat] stopped.')
    return 0


def main(argv=None, lcm_factory=None, out=sys.stdout):
    args = parse_args(argv)
    args.lcm_url = resolve_lcm_url(args.lcm_url)
    refusal = bus_refusal(args.lcm_url, bool(args.replay), args.allow_vehicle_bus)
    if refusal:
        print('[sim_frontseat] refusing to replay: ' + refusal, file=out, flush=True)
        return 2
    if lcm_factory is None:
        import lcm
        lcm_factory = lambda url: lcm.LCM(url) if url else lcm.LCM()  # noqa: E731
    # '' -> lcm.LCM() with no arg: lcm's built-in default (sine mode only)
    lc = lcm_factory(args.lcm_url)
    if args.replay:
        return replay_main(args, lc, out=out)
    return sine_main(args, lc)


if __name__ == '__main__':
    sys.exit(main())
