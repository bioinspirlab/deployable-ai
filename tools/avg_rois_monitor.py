#!/usr/bin/env python
"""
Compare the detector's _.planktivore_LM_AvgRois against simulated-camera ground truth.

Listens on one LCM bus for:
  SIM_TRUTH        per-frame truth JSON from `python3 -m sim replay --truth-channel SIM_TRUTH`
  PER_CLASS_COUNT  per-frame detections from detection_node
  tethys_slate     the _.planktivore_LM_AvgRois / _FrameCount values detection_node publishes

For each slate publish it prints the value next to what the sim says was in view over the
same window, and on exit a summary including the correlation between the two series (the
sim varies the krill count systematically, so a working detector should track it).

    python tools/avg_rois_monitor.py --lcm-url udpm://239.255.76.68:7668?ttl=0 --camera SimLeft
"""

import argparse
import csv
import json
import os
import sys
import time
from collections import deque

import lcm
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lcm_types')))
from mwt import per_class_count_t  # noqa: E402
from lrauv.LCM.HandlerBase import LcmHandlerBase  # noqa: E402

hb = LcmHandlerBase()
AVG_ROIS = '_.planktivore_LM_AvgRois'
FRAME_COUNT = '_.planktivore_LM_FrameCount'


def _slate_value(data, name):
    try:
        msg = hb.decode(data)
        if not msg or name not in hb.get_item_names(msg):
            return None
        return hb.get_variable(name, msg).data[0]
    except Exception:
        return None


class Monitor(object):
    def __init__(self, args):
        self.camera = args.camera
        self.targets = set(args.targets)
        self.truth = deque(maxlen=10000)     # (recv_time, visible, in_volume, scale, visible_large)
        self.counts = deque(maxlen=10000)    # (recv_time, target detections in frame)
        self.last_slate = None
        self.rows = []

    def on_truth(self, channel, data):
        t = json.loads(data.decode())
        self.truth.append((time.time(), t['krill_visible'].get(self.camera, 0),
                           t['krill_in_volume'], t['density_scale'],
                           t.get('krill_visible_large', {}).get(self.camera, 0)))

    def on_counts(self, channel, data):
        m = per_class_count_t.decode(data)
        n = sum(c.count for c in m.class_counts if c.class_name in self.targets)
        self.counts.append((time.time(), n))

    def on_slate(self, channel, data):
        avg = _slate_value(data, AVG_ROIS)
        if avg is None:
            return
        frames = _slate_value(data, FRAME_COUNT)
        now = time.time()
        start = self.last_slate if self.last_slate is not None else now - 1.0
        self.last_slate = now
        tr = [x for x in self.truth if start < x[0] <= now]
        dets = [n for t, n in self.counts if start < t <= now]
        row = {
            'time': round(now, 3),
            'avg_rois': float(avg),
            'frame_count': int(frames or 0),
            'det_per_frame': float(np.mean(dets)) if dets else 0.0,
            'truth_visible': float(np.mean([x[1] for x in tr])) if tr else float('nan'),
            'truth_visible_large': float(np.mean([x[4] for x in tr])) if tr else float('nan'),
            'truth_in_volume': float(np.mean([x[2] for x in tr])) if tr else float('nan'),
            'density_scale': float(np.mean([x[3] for x in tr])) if tr else float('nan'),
        }
        self.rows.append(row)
        ratio = row['det_per_frame'] / row['truth_visible'] if row['truth_visible'] > 0 else float('nan')
        print("[LM_AvgRois] {:6.2f} count/s  frames={:3d}  det/frame={:5.2f}  |  sim: visible={:5.2f} "
              "large={:4.2f} in-volume={:5.1f} scale={:4.2f}  |  det/visible={:4.2f}".format(
                  row['avg_rois'], row['frame_count'], row['det_per_frame'], row['truth_visible'],
                  row['truth_visible_large'], row['truth_in_volume'], row['density_scale'], ratio),
              flush=True)

    def summary(self):
        rows = [r for r in self.rows if r['frame_count'] > 0 and not np.isnan(r['truth_visible'])]
        print("\n[summary] {} slate publishes, {} with frames and sim truth".format(len(self.rows), len(rows)))
        if not rows:
            print("[summary] nothing to compare (no detections/truth on this bus?)")
            return
        avg = np.array([r['avg_rois'] for r in rows])
        dpf = np.array([r['det_per_frame'] for r in rows])
        vis = np.array([r['truth_visible'] for r in rows])
        large = np.array([r['truth_visible_large'] for r in rows])
        fr = np.array([r['frame_count'] for r in rows])
        print("[summary] mean LM_AvgRois       {:.2f} count/s".format(avg.mean()))
        print("[summary] mean inferred frames  {:.1f} per publish".format(fr.mean()))
        print("[summary] mean detections/frame {:.2f}   sim visible krill/frame {:.2f}   ratio {:.2f}".format(
            dpf.mean(), vis.mean(), dpf.mean() / vis.mean() if vis.mean() > 0 else float('nan')))
        if len(rows) > 2 and vis.std() > 0 and avg.std() > 0:
            print("[summary] correlation LM_AvgRois vs sim visible: r = {:.2f}".format(np.corrcoef(avg, vis)[0, 1]))
            print("[summary] correlation det/frame  vs sim visible: r = {:.2f}".format(np.corrcoef(dpf, vis)[0, 1]))
            if large.std() > 0:
                print("[summary] correlation LM_AvgRois vs sim large (>= truth.large_length_px): r = {:.2f}".format(
                    np.corrcoef(avg, large)[0, 1]))

    def write_csv(self, path):
        if not self.rows:
            return
        with open(path, 'w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=list(self.rows[0]))
            w.writeheader()
            w.writerows(self.rows)
        print("[summary] per-publish rows written to {}".format(path))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--lcm-url', required=True)
    p.add_argument('--camera', default='SimLeft', help='sim camera the detector sees')
    p.add_argument('--targets', nargs='+', default=['krill'], help='classes summed into LM_AvgRois')
    p.add_argument('--truth-channel', default='SIM_TRUTH')
    p.add_argument('--counts-channel', default='PER_CLASS_COUNT')
    p.add_argument('--slate-channel', default='tethys_slate')
    p.add_argument('--duration', type=float, default=None, help='seconds (default: until Ctrl-C/SIGTERM)')
    p.add_argument('--csv', default=None, help='write per-publish rows here')
    args = p.parse_args()

    mon = Monitor(args)
    lc = lcm.LCM(args.lcm_url)
    lc.subscribe(args.truth_channel, mon.on_truth)
    lc.subscribe(args.counts_channel, mon.on_counts)
    lc.subscribe(args.slate_channel, mon.on_slate)
    import signal
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    deadline = time.time() + args.duration if args.duration else None
    try:
        while deadline is None or time.time() < deadline:
            lc.handle_timeout(200)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        mon.summary()
        if args.csv:
            mon.write_csv(args.csv)


if __name__ == '__main__':
    main()
