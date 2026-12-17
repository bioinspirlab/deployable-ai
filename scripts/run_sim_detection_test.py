#!/usr/bin/env python3
"""
End-to-end test of the REAL detection node on the simulated camera (no camera/vehicle needed).

  sim replay --(UMANTA_* BayerRG8)--> manta_republisher --(MANTA_* RGB)--> detection_node
      detection_node --(PER_CLASS_COUNT, tethys_slate _.planktivore_LM_AvgRois)--> monitor (here)
      detection_node --> boxed video with the published LM_AvgRois value overlaid
  sim replay --(SIM_TRUTH)--> monitor   (known krill counts, for comparison)

Each run writes to OUT_ROOT/<UTC time>/:
  annotated_<camera>.mp4   boxed detector video with the LM_AvgRois panel
  avg_rois_vs_truth.csv    one row per LM_AvgRois publish, beside the sim truth
  summary.txt              settings + LM_AvgRois vs truth summary (incl. correlation)
  truth.jsonl, manifest.json, *.log
The rendered frames (~2 MB each) are deleted afterwards unless --keep-render.

Runs on an ISOLATED LCM bus, so a running backseat app / frontseat never sees test values.

  scripts/run_sim_detection_test.py                         # 120 s = one cycle of the default sine
  scripts/run_sim_detection_test.py --frames 450 --schedule steps --period 45 --krill-density 600
  scripts/run_sim_detection_test.py --targets krill "krill molt" --camera right --keep-render
  scripts/run_sim_detection_test.py --sim-dir /path/to/kept/render     # replay an earlier render
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
CAM_DIR = os.path.join(REPO, 'bioinsp-triton-cam', 'triton')
VENV_PY = os.path.join(REPO, '.venv', 'bin', 'python')
CONFIG = os.path.join(REPO, 'backseat_app', 'config', 'app_cfg.yaml')
DEFAULT_OUT_ROOT = '/mnt/nvmeData/TritonCam/SimTests'
DEFAULT_BUS = 'udpm://239.255.76.68:7668?ttl=0'
CAMERAS = {'left': ('MANTA_LEFT', 'SimLeft'), 'right': ('MANTA_RIGHT', 'SimRight')}

# Ctrl-C / SIGTERM only set this flag; the loops check it at safe points (raising from the
# handler can land mid-unwind, e.g. while LCM's interrupted select() reports an error).
STOP = threading.Event()


class Interrupted(Exception):
    pass


def _check_stop():
    if STOP.is_set():
        raise Interrupted()


def _on_signal(signum, frame):
    STOP.set()


def _child_env():
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join([REPO, os.path.join(REPO, 'lrauv')])
    # cv2/ultralytics need libGLdispatch loaded early (static-TLS fix on aarch64).
    env.setdefault('LD_PRELOAD', '/lib/aarch64-linux-gnu/libGLdispatch.so.0')
    return env


def _ensure_venv():
    """Re-run under the repo venv (lcm, lrauv, ultralytics live there)."""
    if os.path.realpath(sys.prefix) != os.path.realpath(os.path.join(REPO, '.venv')) \
            and os.path.exists(VENV_PY) and not os.environ.get('SIM_TEST_REEXEC'):
        env = _child_env()
        env['SIM_TEST_REEXEC'] = '1'
        os.execve(VENV_PY, [VENV_PY, os.path.abspath(__file__)] + sys.argv[1:], env)


def _app_bus():
    import yaml
    with open(CONFIG) as f:
        return yaml.safe_load(f).get('lcm_url', '')


def _same_bus(a, b):
    return a.split('?')[0] == b.split('?')[0]


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sim = p.add_argument_group('simulation (ignored with --sim-dir)')
    sim.add_argument('--frames', type=int, default=1200, help='frames to render at 10 Hz (default 1200 = 120 s)')
    sim.add_argument('--krill-density', type=float, help='krill per m^3 (long-run mean)')
    sim.add_argument('--krill-length', type=float, help='mean krill length, mm')
    sim.add_argument('--schedule', choices=['constant', 'sine', 'square', 'ramp', 'triangle', 'steps'])
    sim.add_argument('--period', type=float, help='schedule cycle length, s')
    sim.add_argument('--seed', type=int)
    sim.add_argument('--sim-dir', help='replay this existing render instead of rendering')
    sim.add_argument('--keep-render', action='store_true', help='keep the rendered frames in the run dir')
    det = p.add_argument_group('detector')
    det.add_argument('--weights', help='YOLO weights (default: detection.weights in app_cfg.yaml)')
    det.add_argument('--targets', nargs='+', default=['krill'], metavar='CLASS',
                     help='classes summed into LM_AvgRois (default: krill)')
    det.add_argument('--camera', choices=sorted(CAMERAS), default='left')
    run = p.add_argument_group('run')
    run.add_argument('--out-root', default=DEFAULT_OUT_ROOT, help='default: %(default)s')
    run.add_argument('--name', help='run directory name (default: UTC time)')
    run.add_argument('--bus', default=DEFAULT_BUS, help='LCM bus for the test (default: %(default)s)')
    run.add_argument('--load-timeout', type=float, default=90.0, help='seconds to wait for the model')
    return p.parse_args()


class Run:
    def __init__(self, args):
        self.args = args
        self.cam_channel, self.sim_camera = CAMERAS[args.camera]
        name = args.name or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        self.out = os.path.join(args.out_root, name)
        os.makedirs(self.out, exist_ok=True)
        self.video = os.path.join(self.out, 'annotated_{}.mp4'.format(args.camera))
        self.render_dir = None
        self.procs = {}
        self.env = _child_env()

    def log(self, msg):
        print('[test] ' + msg, flush=True)

    def _start(self, name, cmd, cwd=REPO):
        logf = open(os.path.join(self.out, name + '.log'), 'w')
        proc = subprocess.Popen(cmd, cwd=cwd, env=self.env, stdout=logf, stderr=subprocess.STDOUT)
        self.procs[name] = (proc, logf)
        return proc

    def _stop(self, name, timeout=15.0):
        """SIGTERM and wait, so the node can finalize the video."""
        if name not in self.procs:
            return
        proc, logf = self.procs.pop(name)
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        logf.close()

    def render(self):
        a = self.args
        if a.sim_dir:
            self.render_dir = os.path.abspath(a.sim_dir)
            if not os.path.exists(os.path.join(self.render_dir, 'manifest.json')):
                raise SystemExit('not a sim render: ' + self.render_dir)
            return
        self.render_dir = os.path.join(self.out, 'render')
        cmd = [sys.executable, '-m', 'sim', 'render', '--frames', str(a.frames),
               '--out', self.render_dir, '--camera', self.sim_camera]
        for flag, val in (('--krill-density', a.krill_density), ('--krill-length', a.krill_length),
                          ('--schedule', a.schedule), ('--period', a.period), ('--seed', a.seed)):
            if val is not None:
                cmd += [flag, str(val)]
        self.log('rendering {} frames ({:.0f} s) of {} ...'.format(a.frames, a.frames / 10.0, self.sim_camera))
        t0 = time.time()
        with open(os.path.join(self.out, 'sim_render.log'), 'w') as logf:
            proc = subprocess.Popen(cmd, cwd=CAM_DIR, env=self.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            for line in proc.stdout:
                if STOP.is_set():
                    proc.terminate()
                    proc.wait()
                    raise Interrupted()
                logf.write(line)
                if not line.startswith('frame '):
                    print('  ' + line.rstrip(), flush=True)          # the sim summary
                elif line.startswith('frame ') and int(line.split()[1]) % 100 == 0:
                    print('  ' + line.split(' render=')[0], flush=True)
            if proc.wait() != 0:
                raise SystemExit('sim render failed, see ' + logf.name)
        self.log('rendered in {:.0f} s'.format(time.time() - t0))

    def start_detector(self):
        a = self.args
        cmd = [sys.executable, os.path.join(REPO, 'backseat_app', 'detection', 'detection_node.py'),
               '-c', CONFIG, '--lcm-url', a.bus, '--cam-channel', self.cam_channel,
               '--status-target-class'] + a.targets + ['--annotate-video', self.video]
        if a.weights:
            cmd += ['--weights', os.path.abspath(a.weights)]
        self.log('starting detection_node (loading model) ...')
        proc = self._start('detection_node', cmd)
        log_path = os.path.join(self.out, 'detection_node.log')
        deadline = time.time() + a.load_timeout
        while time.time() < deadline:
            with open(log_path) as f:
                text = f.read()
            if 'DetectionNode online' in text:
                for line in text.splitlines():
                    if 'Slate status' in line or 'status_target' in line:
                        print('  [detection_node] ' + line.split(' ', 3)[-1], flush=True)
                return
            if proc.poll() is not None:
                raise SystemExit('detection_node exited:\n' + '\n'.join(text.splitlines()[-20:]))
            time.sleep(1.0)
            _check_stop()
        raise SystemExit('detection_node did not come up in {:.0f} s'.format(a.load_timeout))

    def run_pipeline(self, monitor):
        import lcm
        a = self.args
        lc = lcm.LCM(a.bus)
        lc.subscribe('SIM_TRUTH', monitor.on_truth)
        lc.subscribe('PER_CLASS_COUNT', monitor.on_counts)
        lc.subscribe('tethys_slate', monitor.on_slate)
        self._start('republisher', [sys.executable, 'manta_republisher.py', '--config', 'camera_config.yaml',
                                    '--lcm-url', a.bus], cwd=CAM_DIR)
        time.sleep(2.0)
        self.log('replaying {} on {} -> {}'.format(self.render_dir, a.bus, self.cam_channel))
        replay = self._start('sim_replay', [sys.executable, '-m', 'sim', 'replay', self.render_dir,
                                            '--lcm-url', a.bus, '--truth-channel', 'SIM_TRUTH'], cwd=CAM_DIR)
        def pump():
            try:
                lc.handle_timeout(200)
            except OSError:                   # select() interrupted by a signal
                if not STOP.is_set():
                    raise
            _check_stop()

        while replay.poll() is None:
            pump()
        end = time.time() + 3.0               # let the last status interval publish
        while time.time() < end:
            pump()

    def finish(self, monitor):
        for name in ('sim_replay', 'republisher', 'detection_node'):
            self._stop(name)
        if monitor is not None:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                monitor.summary()
            print(buf.getvalue(), end='', flush=True)
            monitor.write_csv(os.path.join(self.out, 'avg_rois_vs_truth.csv'))
            self._write_summary(buf.getvalue())
        if self.render_dir and not self.args.sim_dir:
            for f in ('truth.jsonl', 'manifest.json'):
                src = os.path.join(self.render_dir, f)
                if os.path.exists(src):
                    shutil.copy(src, self.out)
            if not self.args.keep_render:
                shutil.rmtree(self.render_dir, ignore_errors=True)
        if os.path.exists(self.video) and os.path.getsize(self.video) > 0:
            self.log('annotated video: ' + self.video)
        self.log('outputs: ' + self.out)

    def _write_summary(self, text):
        a = self.args
        settings = {k: v for k, v in vars(a).items() if v is not None}
        settings.update(cam_channel=self.cam_channel, sim_camera=self.sim_camera, render_dir=self.render_dir)
        with open(os.path.join(self.out, 'summary.txt'), 'w') as f:
            f.write('Sim detection test  {}\n\nsettings:\n'.format(datetime.now(timezone.utc).isoformat()))
            f.write(json.dumps(settings, indent=2, default=str) + '\n\n')
            f.write(text)


def main():
    _ensure_venv()
    args = parse_args()
    if _same_bus(args.bus, _app_bus()) and os.environ.get('ALLOW_APP_BUS') != '1':
        raise SystemExit('refusing to run on the app bus ({}); set ALLOW_APP_BUS=1 to override'.format(args.bus))
    if args.weights and not os.path.exists(args.weights):
        raise SystemExit('weights not found: ' + args.weights)
    sys.path.insert(0, os.path.join(REPO, 'tools'))
    from avg_rois_monitor import Monitor

    run = Run(args)
    print('=' * 60)
    print('  Sim detection test   bus={}'.format(args.bus))
    print('  camera={} ({})  LM_AvgRois sums: {}'.format(args.camera, run.cam_channel, ', '.join(args.targets)))
    print('  weights={}'.format(args.weights or '<from app_cfg.yaml>'))
    print('  output={}'.format(run.out))
    print('=' * 60, flush=True)

    monitor = None
    # Explicit handlers: also works when SIGINT was inherited as ignored (background jobs).
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    try:
        run.render()
        run.start_detector()
        monitor = Monitor(argparse.Namespace(camera=run.sim_camera, targets=args.targets))
        run.run_pipeline(monitor)
    except Interrupted:
        print()
        run.log('interrupted, stopping and saving what ran ...')
    finally:
        run.finish(monitor)


if __name__ == '__main__':
    main()
