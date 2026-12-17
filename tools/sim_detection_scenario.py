#!/usr/bin/env python
"""Repeatable detection-scenario player for real-vehicle actuation tests.

Publishes simulated PER_CLASS_COUNT + DETECTION_STATUS on a timeline and an
IMPORTANT syslog brief per step, so the adaptive backseat produces deterministic
guidance and an operator can confirm rudder/elevator actuation on the in-water
vehicle WITHOUT the camera/detector. Depth comes from the real frontseat.

See docs/superpowers/specs/2026-07-06-backseat-detection-scenario-test-design.md
"""
import copy
import os
import sys

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
for _p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import yaml  # noqa: E402
from mwt import per_class_count_t, class_count_t, detection_status_t  # noqa: E402

STRATEGIES = ('adaptive_yoyo', 'circle_hotspot', 'transect')

DEFAULT_SCENARIO = [
    {'name': 'baseline', 'duration_s': 120, 'signal': 0,
     'brief': 'No target detections',
     'expected': {
         'adaptive_yoyo':  'nominal yoyo transit; GoDown cycles the depth band',
         'circle_hotspot': 'stay in transit (InYoyoCircle=0), no circle',
         'transect':       'nominal yoyo, no transect leg'}},
    {'name': 'target_acquired', 'duration_s': 600, 'signal': 40,
     'brief': 'High siphonophore signal (~40/frame)',
     'expected': {
         'adaptive_yoyo':  'DESCENT holds near peak-count depth; GoDown flips at peak fraction',
         'circle_hotspot': 'high-signal profiles -> InYoyoCircle=1 -> frontseat applies circle rudder',
         'transect':       'yoyo -> hockey-stop -> transect legs (rudder deflects on legs)'}},
    {'name': 'signal_fading', 'duration_s': 120, 'signal': 12,
     'brief': 'Signal decaying (~12/frame)',
     'expected': {
         'adaptive_yoyo':  'ASCENT may flip as smoothed signal drops below peak fraction',
         'circle_hotspot': 'band narrows; low-signal profiles approach exit threshold',
         'transect':       'transect leg may time out; resume yoyo'}},
    {'name': 'target_lost', 'duration_s': 120, 'signal': 0,
     'brief': 'Detections dropped to zero',
     'expected': {
         'adaptive_yoyo':  'resume full-band yoyo',
         'circle_hotspot': 'low-signal profiles -> InYoyoCircle=0 -> return to transit',
         'transect':       'return to nominal yoyo transit'}},
]


def _validate_step(step):
    if not isinstance(step, dict):
        raise ValueError("scenario step must be a mapping, got %r" % (step,))
    if not step.get('name'):
        raise ValueError("scenario step missing 'name': %r" % (step,))
    dur = step.get('duration_s')
    if not isinstance(dur, (int, float)) or dur <= 0:
        raise ValueError("step %r needs duration_s > 0" % (step.get('name'),))
    if step.get('signal') is None and not step.get('counts'):
        raise ValueError(
            "step %r needs 'signal' or 'counts'" % (step.get('name'),))
    return step


def load_scenario(path=None):
    """Return the built-in default (deep-copied) or a validated YAML timeline."""
    if path is None:
        return copy.deepcopy(DEFAULT_SCENARIO)
    with open(path) as f:
        data = yaml.safe_load(f)
    if not isinstance(data, list) or not data:
        raise ValueError("scenario file %s must be a non-empty YAML list" % path)
    return [_validate_step(st) for st in data]


def resolve_counts(step, target_priorities):
    """Explicit per-class counts win; else apply the scalar signal to all classes."""
    if step.get('counts'):
        return {str(k): int(v) for k, v in step['counts'].items()}
    signal = int(step.get('signal', 0) or 0)
    return {str(cls): signal for cls in target_priorities}


def resolve_expected(step, strategy):
    expected = step.get('expected')
    if isinstance(expected, dict):
        return expected.get(strategy, 'see brief')
    return expected if expected else 'see brief'


def format_brief(step, strategy):
    return "INJECT[%s]: %s — EXPECT: %s" % (
        step.get('name', '?'), step.get('brief', ''),
        resolve_expected(step, strategy))


def synth_frame_count(publish_rate_hz, elapsed_s):
    return max(1, round(publish_rate_hz * elapsed_s))


def build_per_class_count(counts, inference_hz, now_us):
    msg = per_class_count_t()
    msg.timestamp = int(now_us)
    msg.inference_hz = float(inference_hz)
    msg.class_counts = []
    for name, count in counts.items():
        cc = class_count_t()
        cc.class_name = name
        cc.count = int(count)
        msg.class_counts.append(cc)
    msg.num_classes = len(msg.class_counts)
    return msg


def build_detection_status(counts, frame_count, now_us):
    msg = detection_status_t()
    msg.timestamp = int(now_us)
    msg.frame_count = int(frame_count)
    msg.class_counts = []
    for name, count in counts.items():
        if count > 0:                      # match the real detector (nonzero only)
            cc = class_count_t()
            cc.class_name = name
            cc.count = int(count)
            msg.class_counts.append(cc)
    msg.num_classes = len(msg.class_counts)
    return msg


def run_scenario(steps, strategy, target_priorities, publish_rate_hz,
                 status_interval_s, emit_syslog, emit_count, emit_status,
                 sleep_fn, now_fn, loop=False, stop=None):
    """Play the timeline, driving emit_* callbacks on an injected clock."""
    if stop is None:
        def stop():
            return False
    period = 1.0 / float(publish_rate_hz)
    while True:
        for step in steps:
            counts = resolve_counts(step, target_priorities)
            emit_syslog(format_brief(step, strategy))
            step_end = now_fn() + float(step['duration_s'])
            last_status = now_fn() - status_interval_s   # first tick emits a status
            while now_fn() < step_end:
                if stop():
                    return
                now = now_fn()
                emit_count(counts, now)
                if (now - last_status) >= status_interval_s:
                    emit_status(counts,
                                synth_frame_count(publish_rate_hz, now - last_status),
                                now)
                    last_status = now
                sleep_fn(period)
        if not loop:
            return


import argparse  # noqa: E402
import logging   # noqa: E402
import signal    # noqa: E402
import time      # noqa: E402

logger = logging.getLogger('SimDetectionScenario')


def build_arg_parser():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('-c', '--config',
                   default='backseat_app/config/app_cfg.yaml',
                   help='app config path (default: %(default)s)')
    p.add_argument('--strategy', required=True, choices=STRATEGIES,
                   help='running backseat strategy (selects EXPECT text)')
    p.add_argument('--scenario', default=None,
                   help='YAML timeline file (default: built-in)')
    g = p.add_mutually_exclusive_group()
    g.add_argument('--loop', dest='loop', action='store_true', default=True,
                   help='repeat the timeline (default)')
    g.add_argument('--once', dest='loop', action='store_false',
                   help='play the timeline once and exit')
    return p


def main(argv=None):
    import lcm
    from lrauv.LCM.SyslogPublisher import SyslogPublisher

    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(name)s %(message)s')

    with open(args.config) as f:
        cfg = yaml.safe_load(f) or {}
    url = cfg['lcm_url']
    count_ch = cfg.get('lcm_per_class_count_channel', 'PER_CLASS_COUNT')
    status_ch = cfg.get('detection_status_channel', 'DETECTION_STATUS')
    syslog_ch = cfg.get('lcm_syslog_channel', 'tethys_syslog')
    target_priorities = cfg.get('target_priorities', []) or []
    rate = float(cfg.get('publish_rate_hz', 1.0) or 1.0)
    status_interval = float(
        (cfg.get('detection', {}) or {}).get('status_interval_s', 10.0))

    steps = load_scenario(args.scenario)
    lc = lcm.LCM(url)
    syspub = SyslogPublisher(lc)

    def emit_syslog(text):
        logger.info(text)
        syspub.publish_syslog(priority='IMPORTANT', msg=text,
                              channel_name=syslog_ch)

    def emit_count(counts, now_s):
        lc.publish(count_ch,
                   build_per_class_count(counts, rate, int(now_s * 1e6)).encode())

    def emit_status(counts, frame_count, now_s):
        lc.publish(status_ch,
                   build_detection_status(counts, frame_count,
                                          int(now_s * 1e6)).encode())

    stop_flag = {'stop': False}

    def _handle(signum, frame):
        stop_flag['stop'] = True
    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    logger.info("scenario player: strategy=%s bus=%s steps=%d loop=%s",
                args.strategy, url, len(steps), args.loop)
    try:
        run_scenario(steps, args.strategy, target_priorities, rate,
                     status_interval, emit_syslog, emit_count, emit_status,
                     time.sleep, time.time, loop=args.loop,
                     stop=lambda: stop_flag['stop'])
    finally:
        # signal drop so the backseat doesn't hold the last high count
        zero = {str(c): 0 for c in target_priorities}
        lc.publish(count_ch,
                   build_per_class_count(zero, rate, int(time.time() * 1e6)).encode())
        logger.info("scenario player stopped; published final zero counts.")
    return 0


if __name__ == '__main__':
    sys.exit(main())
