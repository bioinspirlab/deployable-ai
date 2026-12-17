#!/usr/bin/env python
"""
LCM monitor — live data-flow dashboard for the Triton backseat (read-only tool).

Run on the SAME LCM bus as the app:

    export LCM_DEFAULT_URL='udpm://239.255.76.66:7667?ttl=1'
    python3.8 scripts/lcm_monitor.py                 # live dashboard
    python3.8 scripts/lcm_monitor.py --with-camera   # also watch MANTA_LEFT (heavy)
    python3.8 scripts/lcm_monitor.py --raw           # plain scrolling log
"""
import argparse
import os
import sys
import time
from collections import deque

import lcm

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lcm_types')))
from mwt import per_class_count_t, detection_status_t
from lrauv.LCM.HandlerBase import LcmHandlerBase

hb = LcmHandlerBase()


def _rate(times):
    """Messages/sec from a window of recent arrival timestamps."""
    if len(times) < 2:
        return 0.0
    span = times[-1] - times[0]
    return (len(times) - 1) / span if span > 0 else 0.0


def _slate_vars(data):
    """Decode an LrauvLcmMessage into {name: value}, or None."""
    try:
        msg = hb.decode(data)
    except Exception:
        return None
    if not msg:
        return None
    out = {}
    for name in hb.get_item_names(msg):
        item = hb.get_variable(name, msg)
        try:
            out[name] = item.data[0] if len(item.data) == 1 else list(item.data)
        except Exception:
            out[name] = getattr(item, 'data', None)
    return out


class Dashboard(object):
    def __init__(self, slate_channels, counts_channel, status_channel,
                 guidance_channel, camera_channel=None):
        self.slate_channels = slate_channels
        self.counts_channel = counts_channel
        self.status_channel = status_channel
        self.guidance_channel = guidance_channel
        self.camera_channel = camera_channel

        self.frontseat = {}
        self.counts, self.inference_hz = {}, 0.0
        self.status_frames = 0
        self.guidance = {}
        self.times = {k: deque(maxlen=40) for k in
                      ('camera', 'counts', 'status', 'frontseat', 'guidance')}

    # --- handlers ---
    def on_camera(self, channel, data):
        self.times['camera'].append(time.time())  
        
    def on_counts(self, channel, data):
        try:
            msg = per_class_count_t.decode(data)
        except Exception:
            return
        self.counts = {cc.class_name: cc.count for cc in msg.class_counts}
        self.inference_hz = msg.inference_hz
        self.times['counts'].append(time.time())

    def on_status(self, channel, data):
        try:
            msg = detection_status_t.decode(data)
        except Exception:
            return
        self.status_frames = msg.frame_count
        self.times['status'].append(time.time())

    def on_slate(self, channel, data):
        vals = _slate_vars(data)
        if vals is None:
            return
        self.frontseat.update(vals)
        self.times['frontseat'].append(time.time())

    def on_guidance(self, channel, data):
        vals = _slate_vars(data)
        if vals is None:
            return
        self.guidance.update(vals)
        self.times['guidance'].append(time.time())

    def subscribe(self, lc):
        if self.camera_channel:
            lc.subscribe(self.camera_channel, self.on_camera)
        lc.subscribe(self.counts_channel, self.on_counts)
        lc.subscribe(self.status_channel, self.on_status)
        for ch in self.slate_channels:
            lc.subscribe(ch, self.on_slate)
        lc.subscribe(self.guidance_channel, self.on_guidance)

    # --- rendering ---
    def render(self, url):
        W = 62
        out = ["+" + "-" * W + "+",
               "|" + " LCM bus {}    {}".format(url, time.strftime('%H:%M:%S')).ljust(W) + "|",
               "+" + "-" * W + "+"]

        def sec(label, key):
            out.append("|" + " {}  ({:.1f} Hz)".format(label, _rate(self.times[key])).ljust(W) + "|")

        def row(text):
            out.append("|" + ("     " + text).ljust(W) + "|")

        # (1) camera -> detection
        if self.camera_channel:
            sec("(1) CAMERA -> DETECTION   [MANTA_LEFT]", 'camera')
            row("streaming" if _rate(self.times['camera']) > 0 else "(no frames)")

        # (2) detection -> app
        sec("(2) DETECTION -> APP      [PER_CLASS_COUNT]", 'counts')
        if self.counts:
            row("counts: {}".format({k: v for k, v in self.counts.items()}))
            row("yolo inference: {:.0f} Hz".format(self.inference_hz))
        else:
            row("(waiting for detections)")
        if _rate(self.times['status']) > 0:
            row("DETECTION_STATUS frames={}".format(self.status_frames))

        # (3) frontseat -> app
        sec("(3) FRONTSEAT -> APP      [Universal/_]", 'frontseat')
        if self.frontseat:
            d = self.frontseat
            row("depth={:.1f} m   lat={:.4f}   lon={:.4f}".format(
                d.get('depth', float('nan')), d.get('latitude', float('nan')),
                d.get('longitude', float('nan'))))
        else:
            row("(waiting for frontseat slate)")

        # (4) app -> frontseat
        sec("(4) APP -> FRONTSEAT      [tethys_slate]", 'guidance')
        g = self.guidance
        if g:
            if '_.GoDown' in g:
                gd = g['_.GoDown']
                row("GoDown = {} ({})".format(int(gd), "DIVE" if gd >= 1 else "CLIMB"))
            if '_.YoYoMinDepth' in g and '_.YoYoMaxDepth' in g:
                row("YoYo envelope = [{:.0f} - {:.0f}] m".format(
                    g['_.YoYoMinDepth'], g['_.YoYoMaxDepth']))
            if '_.speed_command' in g:
                row("speed = {:.2f} m/s".format(g['_.speed_command']))
            if '_.planktivore_LM_AvgRois' in g:
                row("planktivore: AvgRois={:.2f}  frames={}".format(
                    g.get('_.planktivore_LM_AvgRois', 0.0),
                    int(g.get('_.planktivore_LM_FrameCount', 0))))
        else:
            row("(waiting for guidance)")

        out.append("+" + "-" * W + "+")
        out.append(" Ctrl-C to stop")
        sys.stdout.write("\033[2J\033[H" + "\n".join(out) + "\n")
        sys.stdout.flush()


def run_dashboard(lc, url, dash):
    dash.subscribe(lc)
    next_draw = 0.0
    try:
        while True:
            lc.handle_timeout(100)
            now = time.time()
            if now >= next_draw:
                dash.render(url)
                next_draw = now + 0.5
    except KeyboardInterrupt:
        sys.stdout.write("\nstopping monitor.\n")


def run_raw(lc, counts_channel, guidance_channel):
    def on_counts(channel, data):
        try:
            msg = per_class_count_t.decode(data)
        except Exception:
            return
        counts = {cc.class_name: cc.count for cc in msg.class_counts}
        print("[{}] inference_hz={:.1f}  counts={}".format(channel, msg.inference_hz, counts))

    def on_guidance(channel, data):
        vals = _slate_vars(data)
        if vals is not None:
            print("[{}] {}".format(channel, vals))

    lc.subscribe(counts_channel, on_counts)
    lc.subscribe(guidance_channel, on_guidance)
    print("monitoring '{}' and '{}' ... Ctrl-C to stop".format(counts_channel, guidance_channel))
    try:
        while True:
            lc.handle_timeout(1000)
    except KeyboardInterrupt:
        print("stopping monitor.")


def main():
    p = argparse.ArgumentParser(description="Live data-flow dashboard for the backseat LCM bus.")
    p.add_argument('--counts-channel', default='PER_CLASS_COUNT')
    p.add_argument('--status-channel', default='DETECTION_STATUS')
    p.add_argument('--guidance-channel', default='tethys_slate',
                   help="channel the backseat publishes guidance on (lcm_data_pub_channel)")
    p.add_argument('--slate-channels', nargs='+', default=['Universal', '_'],
                   help="frontseat slate channels carrying depth/lat/lon")
    p.add_argument('--with-camera', action='store_true',
                   help="also watch MANTA_LEFT (heavy: full image stream)")
    p.add_argument('--camera-channel', default='MANTA_LEFT')
    p.add_argument('--raw', action='store_true', help="plain scrolling log instead of the dashboard")
    args = p.parse_args()

    lc = lcm.LCM()  # honors LCM_DEFAULT_URL
    url = os.environ.get('LCM_DEFAULT_URL', '(default)')

    if args.raw:
        run_raw(lc, args.counts_channel, args.guidance_channel)
    else:
        dash = Dashboard(args.slate_channels, args.counts_channel, args.status_channel,
                         args.guidance_channel,
                         camera_channel=args.camera_channel if args.with_camera else None)
        run_dashboard(lc, url, dash)


if __name__ == '__main__':
    main()
