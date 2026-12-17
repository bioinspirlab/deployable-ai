#!/usr/bin/env python3

import os, sys, math, random
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from mpl_toolkits.mplot3d.art3d import Poly3DCollection

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, _ROOT)

from backseat_app.sampling_strategies.adaptive_yoyo import AdaptiveYoyoStrategy
from backseat_app.sampling_strategies.circle_hotspot import CircleHotspotStrategy

# ── Synthetic environment ───────────────
LAYER_DEPTH = 42.0     
LAYER_SPREAD = 9.0     
LAYER_PEAK_COUNT = 26

# ── Kinematics  ─────────────────────────────────
DT = 1.0
DEFAULT_SPEED = 1.0
PITCH_DEPTH_RATE = 1.5
RUDDER_GAIN_DEG_PS = 0.5
INIT_DEPTH = 5.0


HOTSPOT = None


def sample_count(depth, rng, x=0.0, y=0.0):
    lam = LAYER_PEAK_COUNT * math.exp(-((depth - LAYER_DEPTH) ** 2) / (2 * LAYER_SPREAD ** 2))
    if HOTSPOT is not None:
        cx, cy, r = HOTSPOT
        d2 = (x - cx) ** 2 + (y - cy) ** 2
        lam *= math.exp(-d2 / (2 * r ** 2))
    return rng.poisson(lam) if lam > 0 else 0


def step(pose, cmds):
    pitch = cmds.get('pitch', 0.0)
    speed = cmds.get('speed'); speed = DEFAULT_SPEED if speed is None else float(speed)
    rudder = cmds.get('rudder'); rudder = 0.0 if rudder is None else float(rudder)
    if pitch < -0.1:
        pose['z'] += PITCH_DEPTH_RATE
    elif pitch > 0.1:
        pose['z'] -= PITCH_DEPTH_RATE
    pose['z'] = max(0.5, min(150.0, pose['z']))
    pose['heading'] += math.radians(rudder * RUDDER_GAIN_DEG_PS) * DT
    pose['x'] += speed * math.cos(pose['heading']) * DT
    pose['y'] += speed * math.sin(pose['heading']) * DT


def run(strategy, n_ticks, seed=1):
    rng = np.random.default_rng(seed)
    pose = {'x': 0.0, 'y': 0.0, 'z': INIT_DEPTH, 'heading': 0.0}
    rec = {k: [] for k in ('x', 'y', 'z', 'state', 'count', 'bmin', 'bmax', 'transit')}
    for _ in range(n_ticks):
        count = sample_count(pose['z'], rng, pose['x'], pose['y'])
        cmds = strategy.update(pose['z'], {'krill': count, 'Nanomia bijuga': count})
        rec['x'].append(pose['x']); rec['y'].append(pose['y']); rec['z'].append(pose['z'])
        rec['state'].append(cmds.get('state', 'UNKNOWN'))
        rec['count'].append(int(count))
        rec['bmin'].append(cmds.get('yoyo_min_depth', np.nan))
        rec['bmax'].append(cmds.get('yoyo_max_depth', np.nan))
        rec['transit'].append(cmds.get('in_transit', True))
        step(pose, cmds)
    return {k: np.array(v) for k, v in rec.items()}


# ── Config (matches app_cfg.yaml) ─────────────────────────────────────────────
CFG = {
    'target_priorities': ['krill'],
    'adaptive_yoyo': {
        'peak_fraction': 0.5, 'peak_fraction_descent': 0.5, 'peak_fraction_ascent': 0.5,
        'min_peak_threshold': 5.0, 'min_depth_limit': 20.0, 'max_depth_limit': 80.0,
        'pitch_angle': 15.0, 'median_window_samples': 5, 'ma_window_seconds': 8.0,
        'sampling_rate_hz': 1.0,
    },
    'circle_hotspot': {
        'min_depth_limit': 10.0, 'max_depth_limit': 60.0, 'pitch_angle': 15.0, 'speed': 1.0,
        'signal_threshold': 10.0, 'thresh_high_signal_counts': 1,
        'thresh_low_signal_counts': 8, 'num_profiles_avg_peak_depth': 3,
        'rudder_yoyo_circle': 5.0, 'half_thickness': 5.0, 'circle_shallow_limit': 2.0,
        'circle_deep_limit': None,
        'median_window_samples': 5, 'ma_window_seconds': 8.0, 'sampling_rate_hz': 1.0,
    },
}

STATE_COLORS = {
    'YOYO_DESCENDING': '#d9534f',  # diving
    'YOYO_ASCENDING': '#5cb85c',   # climbing
    'CIRCLE': '#9b59b6',           # station-keeping circle
}


def _layer_slab(ax, xr, yr, depth, half, color, alpha):
    """Translucent horizontal slab marking a depth band."""
    x0, x1 = xr; y0, y1 = yr
    for z in (depth - half, depth + half):
        verts = [[(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)]]
        ax.add_collection3d(Poly3DCollection(verts, color=color, alpha=alpha, linewidths=0))


def plot(rec, title, subtitle, out, circle=False):
    x, y, z = rec['x'], rec['y'], rec['z']
    # give a planar (straight-transect) path some y context so the 3D box reads
    y_span = max(y.max() - y.min(), 1.0)
    if y_span < 20:
        yr = (y.mean() - 30, y.mean() + 30)
    else:
        yr = (y.min() - 5, y.max() + 5)
    xr = (x.min() - 5, x.max() + 5)

    fig = plt.figure(figsize=(9, 7))
    ax = fig.add_subplot(111, projection='3d')

    # krill layer (gaussian extent: peak ± spread)
    _layer_slab(ax, xr, yr, LAYER_DEPTH, LAYER_SPREAD, '#2e7d32', 0.10)

    # narrowed circle band, if any: where the vehicle is circling
    if circle:
        cmask = rec['state'] == 'CIRCLE'
        if cmask.any():
            bmin = np.nanmin(rec['bmin'][cmask]); bmax = np.nanmax(rec['bmax'][cmask])
            cx = (x[cmask].min() - 3, x[cmask].max() + 3)
            cy = (y[cmask].min() - 3, y[cmask].max() + 3)
            _layer_slab(ax, cx, cy, 0.5 * (bmin + bmax), 0.5 * (bmax - bmin),
                        '#9b59b6', 0.16)

    # trajectory coloured by state
    for st, col in STATE_COLORS.items():
        m = rec['state'] == st
        if m.any():
            ax.scatter(x[m], y[m], z[m], s=6, color=col, depthshade=False,
                       label={'YOYO_DESCENDING': 'diving', 'YOYO_ASCENDING': 'climbing',
                              'CIRCLE': 'circle (station-keeping)'}[st])
    ax.plot(x, y, z, color='0.6', lw=0.4, alpha=0.6)

    # detections (count-weighted)
    d = rec['count'] > 0
    ax.scatter(x[d], y[d], z[d], s=2 + rec['count'][d] * 0.8, color='#c0392b',
               alpha=0.22, edgecolors='none')

    ax.scatter([x[0]], [y[0]], [z[0]], color='k', marker='D', s=40, label='start')

    ax.set_xlabel('x (m)'); ax.set_ylabel('y (m)'); ax.set_zlabel('depth (m)')
    ax.set_xlim(*xr); ax.set_ylim(*yr)
    ax.set_zlim(max(80, z.max() + 5), 0)  # depth down, surface at top
    ax.set_box_aspect((2.0, 1.1, 1.2))
    ax.set_title(title + '\n' + subtitle, fontsize=11)
    ax.legend(loc='upper left', fontsize=8)
    ax.view_init(elev=20, azim=-66)
    fig.tight_layout()
    os.makedirs(os.path.join(_ROOT, 'docs/figures'), exist_ok=True)
    p = os.path.join(_ROOT, 'docs/figures', out)
    fig.savefig(p, dpi=140)
    plt.close()
    print('saved', p)


def main():
    global HOTSPOT

    HOTSPOT = None
    ay = run(AdaptiveYoyoStrategy(CFG), n_ticks=460, seed=3)
    plot(ay,
         'Adaptive yo-yo — full-band depth search',
         f'yo-yos across the whole [20–80 m] band, flipping on the off-peak edge '
         f'near the {LAYER_DEPTH:.0f} m layer',
         'strategy_3d_adaptive_yoyo.png', circle=False)

    HOTSPOT = (230.0, 0.0, 55.0)
    ch = run(CircleHotspotStrategy(CFG), n_ticks=680, seed=3)
    plot(ch,
         'Circle hotspot — transit then narrowed-band circling',
         'straight yo-yo across [10–60 m] until it hits the patch, then circles '
         'in a narrowed band locked on the layer',
         'strategy_3d_circle_hotspot.png', circle=True)


if __name__ == '__main__':
    main()
