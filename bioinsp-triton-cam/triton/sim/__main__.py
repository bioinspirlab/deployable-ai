"""
Simulated stereo camera rig: render frames (live on LCM, or to disk) and replay pre-rendered runs.

    cd triton
    # pre-render 10 minutes at 10 Hz (raw Bayer PNGs + truth.jsonl + manifest.json)
    python3 -m sim render --frames 6000 --out /mnt/nvmeData/sim/run1
    # feed the pipeline in real time from disk, as the cameras would (UMANTA_* channels)
    python3 -m sim replay /mnt/nvmeData/sim/run1 --loop
    # or render straight onto LCM (~8 Hz on the Orin with default settings)
    python3 -m sim live

Overrides: --krill-density 500 --krill-length 25 --schedule steps --seed 3
"""

import argparse
import glob
import json
import os
import sys
import time

import cv2

from .simulator import DEFAULT_CONFIG, SimulatedCameraRig, load_config

MANIFEST = 'manifest.json'
TRUTH = 'truth.jsonl'


def _image_t():
    mwt = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'mwt-lcm-types')
    sys.path.insert(0, os.path.normpath(mwt))
    from mwt import image_t
    return image_t


def _to_lcm(image_t, raw, utime, fmt, quality):
    msg = image_t()
    msg.utime = utime
    msg.height, msg.width = raw.shape
    if fmt == 'bayer':
        msg.row_stride = msg.width
        msg.pixelformat = image_t.PIXEL_FORMAT_BAYER_RGGB
        msg.data = raw.tobytes()
    else:
        # Same path as the driver: BayerRG2RGB on an RGGB mosaic yields BGR, which imencode expects.
        bgr = cv2.cvtColor(raw, cv2.COLOR_BayerRG2RGB)
        if fmt == 'mjpeg':
            msg.row_stride = 0
            msg.pixelformat = image_t.PIXEL_FORMAT_MJPEG
            msg.data = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()
        else:
            msg.row_stride = msg.width * 3
            msg.pixelformat = image_t.PIXEL_FORMAT_BGR
            msg.data = bgr.tobytes()
    msg.size = len(msg.data)
    return msg


class _Publisher:
    def __init__(self, url, fmt, quality):
        import lcm
        self.image_t = _image_t()
        self.lc = lcm.LCM(url)
        self.fmt, self.quality = fmt, quality

    def publish(self, channel, raw, utime):
        self.lc.publish(channel, _to_lcm(self.image_t, raw, utime, self.fmt, self.quality).encode())


class _Pacer:
    def __init__(self, rate):
        self.period = 1.0 / rate
        self.next_t = time.time()

    def wait(self):
        self.next_t += self.period
        delay = self.next_t - time.time()
        if delay > 0:
            time.sleep(delay)
        else:
            self.next_t = time.time()   # falling behind: don't try to catch up in a burst


def _progress(truth, extra=''):
    large = truth.get('krill_visible_large', {})
    vis = ' '.join(f'{k}={v}/{large.get(k, "?")}' for k, v in truth['krill_visible'].items())
    print(f"frame {truth['frame_id']} t={truth['t']:.1f}s krill={truth['krill_in_volume']} "
          f"visible/large[{vis}]{extra}", flush=True)


def cmd_render(args, cfg, live):
    sim = SimulatedCameraRig(cfg, seed=args.seed)
    print(sim.summary(), flush=True)
    lcm_cfg = cfg.get('lcm', {})
    pub = None
    if live:
        fmt = args.lcm_format or lcm_cfg.get('format', 'bayer')
        pub = _Publisher(args.lcm_url or lcm_cfg.get('url', 'udpm://239.255.76.67:7667?ttl=0'), fmt,
                         int(lcm_cfg.get('mjpeg_quality', 95)))
        print(f"publishing {fmt} on {', '.join(c.channel for c in sim.cameras)}", flush=True)
    out = getattr(args, 'out', None)
    truth_f = None
    if out:
        for cam in sim.cameras:
            os.makedirs(os.path.join(out, cam.display_name), exist_ok=True)
        with open(os.path.join(out, MANIFEST), 'w') as f:
            json.dump({'frame_rate': sim.frame_rate,
                       'cameras': [{'name': c.display_name, 'channel': c.channel,
                                    'rig_camera': c.rig_camera.name} for c in sim.cameras],
                       'config': cfg}, f, indent=2)
        truth_f = open(os.path.join(out, TRUTH), 'w')
    channels = {c.display_name: c.channel for c in sim.cameras}
    pacer = _Pacer(sim.frame_rate) if live else None
    n = 0
    try:
        while args.frames <= 0 or n < args.frames:
            t0 = time.time()
            frames, truth = sim.step(include_objects=args.truth_objects)
            render_s = time.time() - t0
            for name, frame in frames.items():
                raw = frame.as_numpy_ndarray()[..., 0]
                if pub:
                    pub.publish(channels[name], raw, truth['utime'])
                if out:
                    stem = os.path.join(out, name, f'{name}_{truth["frame_id"]:06d}')
                    cv2.imwrite(stem + '.png', raw)
                    if args.preview:
                        cv2.imwrite(stem + '.jpg', cv2.cvtColor(raw, cv2.COLOR_BayerRG2RGB))
            if truth_f:
                truth_f.write(json.dumps(truth) + '\n')
            n += 1
            _progress(truth, f' render={render_s * 1000:.0f}ms')
            if pacer:
                pacer.wait()
    except KeyboardInterrupt:
        pass
    finally:
        if truth_f:
            truth_f.close()


def cmd_replay(args):
    with open(os.path.join(args.dir, MANIFEST)) as f:
        manifest = json.load(f)
    truths = []
    truth_path = os.path.join(args.dir, TRUTH)
    if os.path.exists(truth_path):
        with open(truth_path) as f:
            truths = [json.loads(line) for line in f if line.strip()]
    cams = manifest['cameras']
    files = {c['name']: sorted(glob.glob(os.path.join(args.dir, c['name'], '*.png'))) for c in cams}
    n_frames = min(len(v) for v in files.values())
    if n_frames == 0:
        sys.exit(f"no frames in {args.dir}")
    rate = args.fps or manifest['frame_rate']
    lcm_cfg = manifest.get('config', {}).get('lcm', {})
    fmt = args.lcm_format or lcm_cfg.get('format', 'bayer')
    pub = _Publisher(args.lcm_url or lcm_cfg.get('url', 'udpm://239.255.76.67:7667?ttl=0'), fmt,
                     int(lcm_cfg.get('mjpeg_quality', 95)))
    print(f"replaying {n_frames} frames at {rate:g} Hz as {fmt} on "
          f"{', '.join(c['channel'] for c in cams)}{' (looping)' if args.loop else ''}", flush=True)
    # Replay utimes are wall-clock; truth lines carry the original frame_id/t for matching.
    pacer = _Pacer(rate)
    try:
        while True:
            for i in range(n_frames):
                utime = int(time.time() * 1e6)
                for c in cams:
                    raw = cv2.imread(files[c['name']][i], cv2.IMREAD_UNCHANGED)
                    pub.publish(c['channel'], raw, utime)
                if i < len(truths):
                    if args.truth_channel:
                        # Raw JSON bytes (no LCM type): this frame's truth, stamped with replay utime.
                        pub.lc.publish(args.truth_channel,
                                       json.dumps(dict(truths[i], utime=utime)).encode())
                    _progress(truths[i], f' utime={utime}')
                pacer.wait()
            if not args.loop:
                break
    except KeyboardInterrupt:
        pass


def main():
    p = argparse.ArgumentParser(description='Simulated midwater stereo camera (BayerRG8)',
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    def scene_args(sp):
        sp.add_argument('--config', default=DEFAULT_CONFIG)
        sp.add_argument('--frames', type=int, default=0, help='number of frames (0 = until Ctrl-C)')
        sp.add_argument('--fps', type=float, help='override frame_rate (sets the scene time step)')
        sp.add_argument('--seed', type=int)
        sp.add_argument('--truth-objects', action='store_true', help='include every krill in the truth')
        sp.add_argument('--krill-density', type=float, help='override krill.density_per_m3')
        sp.add_argument('--krill-length', type=float, help='override krill.length_mean_mm')
        sp.add_argument('--schedule', choices=['constant', 'sine', 'square', 'ramp', 'triangle', 'steps'])
        sp.add_argument('--period', type=float, help='schedule cycle length in s (steps: split evenly)')
        sp.add_argument('--camera', action='append', metavar='NAME',
                        help='render only this camera (repeatable; default: all in the config)')

    r = sub.add_parser('render', help='render frames to disk for later replay')
    scene_args(r)
    r.add_argument('--out', required=True, help='output directory')
    r.add_argument('--preview', action='store_true', help='also write debayered JPEG previews')

    lv = sub.add_parser('live', help='render and publish on LCM in real time')
    scene_args(lv)
    lv.add_argument('--lcm-format', choices=['bayer', 'mjpeg', 'bgr'])
    lv.add_argument('--lcm-url', help='override lcm.url (e.g. an isolated group for testing)')
    lv.add_argument('--out', help='also save frames + truth here')
    lv.add_argument('--preview', action='store_true')

    rp = sub.add_parser('replay', help='publish a pre-rendered run on LCM in real time')
    rp.add_argument('dir')
    rp.add_argument('--fps', type=float, help='override the rendered frame rate')
    rp.add_argument('--loop', action='store_true')
    rp.add_argument('--lcm-format', choices=['bayer', 'mjpeg', 'bgr'])
    rp.add_argument('--lcm-url', help='override lcm.url (e.g. an isolated group for testing)')
    rp.add_argument('--truth-channel', help='also publish each frame\'s truth as JSON on this channel')
    sp = sub.add_parser('sprites', help='cut krill sprites from real frames for krill.sprites')
    sp.add_argument('frames', nargs='+', help='real camera frames (8-bit BGR images)')
    sp.add_argument('--out', default=os.path.join(os.path.dirname(DEFAULT_CONFIG), 'sprites', 'krill_sprites.npz'))
    sp.add_argument('--min-length', type=float, default=40.0, help='minimum sprite length (px)')
    args = p.parse_args()

    if args.cmd == 'sprites':
        from .sprites import extract
        import numpy as np
        data = extract(args.frames, min_length_px=args.min_length)
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        np.savez_compressed(args.out, **data)
        print(f"{len(data['lengths'])} sprites (length {data['lengths'].min():.0f}-"
              f"{data['lengths'].max():.0f} px) -> {args.out}")
        return
    if args.cmd == 'replay':
        cmd_replay(args)
        return
    if args.cmd == 'render' and args.frames <= 0:
        p.error('render needs --frames')
    cfg = load_config(args.config)
    if args.fps:
        cfg['frame_rate'] = args.fps
    if args.krill_density is not None:
        cfg.setdefault('krill', {})['density_per_m3'] = args.krill_density
    if args.krill_length is not None:
        cfg.setdefault('krill', {})['length_mean_mm'] = args.krill_length
    if args.camera:
        known = [c['name'] for c in cfg.get('cameras', [])]
        unknown = [c for c in args.camera if c not in known]
        if unknown:
            p.error(f"unknown camera(s) {unknown}; config has {known}")
        cfg['cameras'] = [c for c in cfg['cameras'] if c['name'] in args.camera]
    sched = cfg.setdefault('krill', {}).setdefault('schedule', {})
    if args.schedule:
        sched['type'] = args.schedule
    if args.period:
        sched['period_s'] = args.period
        sched['step_s'] = args.period / len(sched.get('steps', [0.5, 1.0, 1.5]))
    cmd_render(args, cfg, live=args.cmd == 'live')


if __name__ == '__main__':
    main()
