#!/usr/bin/env python3
"""
run_3d_visualization.py — 3D trajectory visualiser for the sampling strategies.

Runs every strategy variant on the krill (gaussian) and siphonophore (sparse)
distributions, integrating x/y/depth from the strategy's pitch/speed/rudder
commands, and produces:

    sim_3d_results/<YYYYMMDD_HHMMSS>/
        trajectory_<run>_<distribution>.html        (interactive 3D Plotly)
        metrics_comparison_<distribution>.png       (multi-panel matplotlib)
        decisions_adaptive_yoyo_<distribution>.png  (flip-decision rationale)
        metrics_table.csv                            (one row per run)

Variants generated:
    adaptive_yoyo                — original Adaptive YoYo
    spiral                       — new YoYo-Circle Hotspot (sci2-style)
    transect_straight            — hockey-stop + flat transect along heading
    transect_circle              — hockey-stop + steady-rudder circle
    transect_spiral              — hockey-stop + expanding spiral
    multi_vehicle                — scout (adaptive_yoyo) + follower
                                   (coordinated_transect) in lockstep

Usage:
    python run_3d_visualization.py
    python run_3d_visualization.py --ticks 2000
    python run_3d_visualization.py --out my_dir
"""

import sys, os, math, random, argparse, copy, csv, datetime
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import List, Dict, Tuple, Optional, Callable
from unittest.mock import patch

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import plotly.graph_objects as go

_ROOT = os.path.abspath(os.path.dirname(__file__))
sys.path.insert(0, _ROOT)

from backseat_app.sampling_strategies.adaptive_yoyo       import AdaptiveYoyoStrategy
from backseat_app.sampling_strategies.transect_strategy   import TransectStrategy
from backseat_app.sampling_strategies.spiral_strategy     import SpiralStrategy
from backseat_app.sampling_strategies.coordinated_transect import CoordinatedTransectStrategy

from run_simulation import (
    DistParams, DISTRIBUTIONS, sample_sensor, make_base_cfg,
)

# ─── Kinematic constants ─────────────────────────────────────────────────────
DT                 = 1.0    # 1 tick = 1 s
DEFAULT_SPEED      = 1.0    # m/s when the strategy returns speed=None
PITCH_DEPTH_RATE   = 1.5    # m / tick when |pitch| > 0.1
RUDDER_GAIN_DEG_PS = 0.5    # turn rate per degree of rudder command
INIT_DEPTH         = 5.0
FOLLOWER_X_OFFSET  = 0.0    # follower starts at same XY as scout
FOLLOWER_Y_OFFSET  = 80.0

# ─── Visualisation constants ─────────────────────────────────────────────────
STATE_COLORS = {
    'YOYO_DESCENDING': '#4A90D9',
    'YOYO_ASCENDING':  '#5CB85C',
    'HOCKEY_STOP':     '#F0AD4E',
    'TRANSECT':        '#FFB300',   # amber (was red, conflicted with detections)
    'CIRCLE':          '#9B59B6',
}

RUN_LABELS = {
    'adaptive_yoyo':     'Adaptive YoYo',
    'spiral':            'YoYo-Circle Hotspot',
    'transect_straight': 'Hockey-stop → Straight',
    'transect_circle':   'Hockey-stop → Circle',
    'transect_spiral':   'Hockey-stop → Spiral',
    'multi_vehicle':     'Scout + Follower (2 LRAUVs)',
}

RUN_COLORS = {
    'adaptive_yoyo':     '#2196F3',
    'spiral':            '#9C27B0',
    'transect_straight': '#4CAF50',
    'transect_circle':   '#FF9800',
    'transect_spiral':   '#E91E63',
    'multi_vehicle':     '#00BCD4',
}


# ─── Trajectory container ────────────────────────────────────────────────────

@dataclass
class Trajectory:
    run_name: str
    dist: DistParams
    vehicle_id: str = 'V1'
    ticks:    List[float] = field(default_factory=list)
    xs:       List[float] = field(default_factory=list)
    ys:       List[float] = field(default_factory=list)
    zs:       List[float] = field(default_factory=list)
    headings: List[float] = field(default_factory=list)
    states:   List[str]   = field(default_factory=list)
    counts:   List[int]   = field(default_factory=list)
    smoothed: List[float] = field(default_factory=list)
    # Optional per-tick extras (filled in only by strategies that provide them)
    peak:        List[float] = field(default_factory=list)
    peak_depth:  List[float] = field(default_factory=list)
    threshold:   List[float] = field(default_factory=list)
    events:      List[Tuple[int, str]] = field(default_factory=list)  # (tick, label)


# ─── Kinematic integrator ────────────────────────────────────────────────────

def step_kinematics(pose: dict, cmds: dict) -> None:
    """Mutate ``pose`` (keys: x, y, z, heading) in place by one tick."""
    pitch  = cmds.get('pitch', 0.0)
    speed  = cmds.get('speed')
    rudder = cmds.get('rudder')

    speed  = DEFAULT_SPEED if speed  is None else float(speed)
    rudder = 0.0           if rudder is None else float(rudder)

    if pitch < -0.1:
        pose['z'] += PITCH_DEPTH_RATE
    elif pitch > 0.1:
        pose['z'] -= PITCH_DEPTH_RATE
    pose['z'] = max(0.5, min(150.0, pose['z']))

    pose['heading'] += math.radians(rudder * RUDDER_GAIN_DEG_PS) * DT
    pose['heading'] = (pose['heading'] + math.pi) % (2 * math.pi) - math.pi
    pose['x'] += speed * math.cos(pose['heading']) * DT
    pose['y'] += speed * math.sin(pose['heading']) * DT


# ─── Strategy factories (one per run name) ───────────────────────────────────

def _transect_with(pattern: str):
    def factory(cfg):
        cfg = copy.deepcopy(cfg)
        cfg.setdefault('transect', {})['post_detection_pattern'] = pattern
        return TransectStrategy(cfg)
    return factory

SINGLE_STRATEGY_FACTORIES: Dict[str, Callable[[dict], object]] = {
    'adaptive_yoyo':     lambda cfg: AdaptiveYoyoStrategy(cfg),
    'spiral':            lambda cfg: SpiralStrategy(cfg),
    'transect_straight': _transect_with('straight'),
    'transect_circle':   _transect_with('circle'),
    'transect_spiral':   _transect_with('spiral'),
}


# ─── Single-vehicle simulation ───────────────────────────────────────────────

def simulate(run_name: str, cfg: dict, dist: DistParams,
             n_ticks: int, seed: int = 0) -> Trajectory:
    rng = random.Random(seed * 997 + hash(run_name + dist.name) % 9999)
    sim_t = [0.0]

    def fake_time():
        return sim_t[0]

    traj = Trajectory(run_name, dist)

    with patch('time.time', fake_time):
        strategy = SINGLE_STRATEGY_FACTORIES[run_name](cfg)

        pose = {'x': 0.0, 'y': 0.0, 'z': INIT_DEPTH, 'heading': 0.0}
        prev_state: Optional[str] = None

        for i in range(n_ticks):
            sim_t[0] = float(i) * DT
            count = sample_sensor(pose['z'], dist, rng)
            cmds = strategy.update(pose['z'], {'krill': count})

            traj.ticks.append(float(i))
            traj.xs.append(pose['x']); traj.ys.append(pose['y']); traj.zs.append(pose['z'])
            traj.headings.append(pose['heading'])
            traj.states.append(cmds.get('state', 'UNKNOWN'))
            traj.counts.append(int(count))
            traj.smoothed.append(float(cmds.get('smoothed_signal', count)))
            if 'current_peak' in cmds:
                traj.peak.append(float(cmds['current_peak']))
                traj.peak_depth.append(float(cmds.get('current_peak_depth', 0.0)))
                traj.threshold.append(float(cmds.get('threshold', 0.0)))

            new_state = cmds.get('state')
            if prev_state is not None and new_state != prev_state:
                traj.events.append((i, f'{prev_state}→{new_state}'))
            prev_state = new_state

            step_kinematics(pose, cmds)

    return traj


# ─── Multi-vehicle (scout + follower) simulation ────────────────────────────

def simulate_multi_vehicle(cfg: dict, dist: DistParams, n_ticks: int,
                           seed: int = 0,
                           min_high_sig_profiles: int = 6,
                           min_peak_signal: float = 5.0,
                           refine_tolerance_m: float = 2.0
                           ) -> Tuple[Trajectory, Trajectory, List[Tuple[int, float]]]:
    """
    Scout = AdaptiveYoyoStrategy (tracks running smoothed-signal peak).
    Follower = CoordinatedTransectStrategy (idle yoyo until set_target_depth).

    At the end of each scout up- or down-leg (detected via state flip) the
    coordinator records (peak_depth, peak_signal).  The scout's MA filter
    introduces direction-asymmetric lag, so a *signal²-weighted mean* of
    the last ``min_high_sig_profiles`` qualifying leg-peaks is used as
    the broadcast value (strong-signal observations dominate, cancelling
    lag from weak ones).  A leg-peak qualifies if its peak signal is at
    least ``min_peak_signal``.  Subsequent profiles refine the estimate;
    the follower's target depth is updated when the estimate shifts by
    more than ``refine_tolerance_m`` metres.

    Returns (scout_trajectory, follower_trajectory, handoff_events).
    """
    rng_scout    = random.Random(seed * 991 + hash('scout' + dist.name) % 9999)
    rng_follower = random.Random(seed * 991 + hash('follower' + dist.name) % 9999)
    sim_t = [0.0]

    def fake_time():
        return sim_t[0]

    scout_traj    = Trajectory('multi_vehicle', dist, vehicle_id='scout')
    follower_traj = Trajectory('multi_vehicle', dist, vehicle_id='follower')

    handoffs: List[Tuple[int, float]] = []

    with patch('time.time', fake_time):
        scout = AdaptiveYoyoStrategy(cfg)
        follower = CoordinatedTransectStrategy(cfg)

        scout_pose    = {'x': 0.0, 'y': 0.0, 'z': INIT_DEPTH, 'heading': 0.0}
        follower_pose = {'x': FOLLOWER_X_OFFSET, 'y': FOLLOWER_Y_OFFSET,
                         'z': INIT_DEPTH, 'heading': 0.0}

        # Rolling list of (peak_depth, peak_signal) from each qualifying leg.
        profile_peaks: List[Tuple[float, float]] = []
        last_broadcast_depth: Optional[float] = None
        prev_scout_state: Optional[str] = None
        # adaptive_yoyo resets current_peak at each flip, so the values at
        # the flip-tick already reflect the *new* leg. We need the depth at
        # which the running peak sat just *before* the flip — track lagged
        # values from the previous tick.
        prev_peak_depth: Optional[float] = None
        prev_peak_signal: float = 0.0

        for i in range(n_ticks):
            sim_t[0] = float(i) * DT

            count_s = sample_sensor(scout_pose['z'],    dist, rng_scout)
            count_f = sample_sensor(follower_pose['z'], dist, rng_follower)

            cmds_s = scout.update(scout_pose['z'],       {'krill': count_s})
            cmds_f = follower.update(follower_pose['z'], {'krill': count_f})

            # Record
            for traj, pose, count, cmds in (
                (scout_traj,    scout_pose,    count_s, cmds_s),
                (follower_traj, follower_pose, count_f, cmds_f),
            ):
                traj.ticks.append(float(i))
                traj.xs.append(pose['x']); traj.ys.append(pose['y']); traj.zs.append(pose['z'])
                traj.headings.append(pose['heading'])
                traj.states.append(cmds.get('state', 'UNKNOWN'))
                traj.counts.append(int(count))
                traj.smoothed.append(float(cmds.get('smoothed_signal', count)))

            # Scout profile end → maybe broadcast peak depth to follower.
            # Use the *previous* tick's peak (pre-flip values) because the
            # strategy has already reset them this tick.
            state_s = cmds_s.get('state')
            if prev_scout_state is not None and state_s != prev_scout_state \
                    and {prev_scout_state, state_s} == {'YOYO_DESCENDING', 'YOYO_ASCENDING'}:
                if prev_peak_depth is not None and prev_peak_signal >= min_peak_signal:
                    profile_peaks.append((prev_peak_depth, prev_peak_signal))

                    if len(profile_peaks) >= min_high_sig_profiles:
                        # Signal² weighting: strongest legs dominate, washing out
                        # the asymmetric lag from weaker ones.
                        wsum = sum(s * s for _, s in profile_peaks)
                        if wsum > 0:
                            est = sum(d * s * s for d, s in profile_peaks) / wsum
                            if last_broadcast_depth is None:
                                handoffs.append((i, est))
                                scout_traj.events.append((i, f'handoff → {est:.1f}m'))
                                follower_traj.events.append((i, f'recv target {est:.1f}m'))
                                follower.set_target_depth(est)
                                last_broadcast_depth = est
                            elif abs(est - last_broadcast_depth) > refine_tolerance_m:
                                follower.set_target_depth(est)
                                last_broadcast_depth = est
            prev_scout_state  = state_s
            prev_peak_depth   = cmds_s.get('current_peak_depth')
            prev_peak_signal  = float(cmds_s.get('current_peak', 0.0))

            step_kinematics(scout_pose,    cmds_s)
            step_kinematics(follower_pose, cmds_f)

    return scout_traj, follower_traj, handoffs


# ─── Distribution rendering (density-weighted scatter cloud) ─────────────────

def build_distribution_traces(dist: DistParams,
                              x_range: Tuple[float, float],
                              y_range: Tuple[float, float],
                              z_range: Tuple[float, float]) -> list:
    rng = np.random.default_rng(42)
    if dist.kind == 'gaussian':
        n_pts = 4000
        xs = rng.uniform(*x_range, n_pts)
        ys = rng.uniform(*y_range, n_pts)
        # Sample z from the gaussian so points concentrate at peak_depth
        zs = rng.normal(dist.peak_depth, dist.spread, n_pts)
        zs = np.clip(zs, *z_range)
        density = dist.max_density * np.exp(
            -((zs - dist.peak_depth) ** 2) / (2 * dist.spread ** 2)
        )
        return [go.Scatter3d(
            x=xs, y=ys, z=zs,
            mode='markers',
            marker=dict(size=3.2, color=density,
                        colorscale='Greens', opacity=0.18,
                        cmin=0, cmax=float(density.max()), showscale=False),
            name=dist.label,
            hoverinfo='skip',
        )]
    # sparse zone: uniform purple haze inside [zone_top, zone_bottom]
    n_pts = 1500
    xs = rng.uniform(*x_range, n_pts)
    ys = rng.uniform(*y_range, n_pts)
    zs = rng.uniform(dist.zone_top, dist.zone_bottom, n_pts)
    return [go.Scatter3d(
        x=xs, y=ys, z=zs,
        mode='markers',
        marker=dict(size=2.5, color='mediumorchid', opacity=0.12),
        name=dist.label,
        hoverinfo='skip',
    )]


# ─── Trajectory rendering ────────────────────────────────────────────────────

def trajectory_traces(traj: Trajectory,
                      line_color: str = 'lightgrey',
                      name_prefix: str = '',
                      show_state_markers: bool = True) -> list:
    xs = np.array(traj.xs); ys = np.array(traj.ys); zs = np.array(traj.zs)
    states = np.array(traj.states); counts = np.array(traj.counts)
    if name_prefix:
        npfx = f'{name_prefix} '
    else:
        npfx = ''

    traces = [go.Scatter3d(
        x=xs, y=ys, z=zs,
        mode='lines',
        line=dict(color=line_color, width=2),
        name=f'{npfx}path',
        hoverinfo='skip',
        showlegend=True,
    )]

    if show_state_markers:
        for state, col in STATE_COLORS.items():
            mask = (states == state)
            if not np.any(mask):
                continue
            traces.append(go.Scatter3d(
                x=xs[mask], y=ys[mask], z=zs[mask],
                mode='markers',
                marker=dict(size=2.5, color=col, opacity=0.85),
                name=f'{npfx}{state}',
                hovertemplate=(f'<b>{state}</b><br>'
                               'x=%{x:.0f}m  y=%{y:.0f}m  depth=%{z:.1f}m<extra></extra>'),
            ))

    det_mask = counts > 0
    if np.any(det_mask):
        sizes = 3 + np.clip(counts[det_mask] / 8.0, 0, 14)
        traces.append(go.Scatter3d(
            x=xs[det_mask], y=ys[det_mask], z=zs[det_mask],
            mode='markers',
            marker=dict(size=sizes, color='red', opacity=0.85, symbol='circle',
                        line=dict(color='darkred', width=0.5)),
            name=f'{npfx}detection',
            text=counts[det_mask],
            hovertemplate='<b>detection</b><br>count=%{text}<br>depth=%{z:.1f}m<extra></extra>',
        ))

    traces.append(go.Scatter3d(
        x=[xs[0]], y=[ys[0]], z=[zs[0]],
        mode='markers',
        marker=dict(size=8, color='black', symbol='diamond'),
        name=f'{npfx}start',
    ))
    return traces


def _layout_for_3d(title: str, xr, yr, zr) -> dict:
    return dict(
        title=title,
        scene=dict(
            xaxis_title='x (m)',
            yaxis_title='y (m)',
            zaxis_title='depth (m)',
            xaxis=dict(range=list(xr)),
            yaxis=dict(range=list(yr)),
            zaxis=dict(range=list(zr), autorange='reversed'),
            aspectmode='data',
        ),
        legend=dict(itemsizing='constant'),
        margin=dict(l=0, r=0, t=40, b=0),
    )


def plot_3d_single(traj: Trajectory, out_path: str) -> None:
    xs = np.array(traj.xs); ys = np.array(traj.ys); zs = np.array(traj.zs)
    pad = 30.0
    xr = (float(xs.min()) - pad, float(xs.max()) + pad)
    yr = (float(ys.min()) - pad, float(ys.max()) + pad)
    zr = (0.0, max(80.0, float(zs.max()) + 10.0))

    fig = go.Figure()
    for t in build_distribution_traces(traj.dist, xr, yr, zr):
        fig.add_trace(t)
    for t in trajectory_traces(traj):
        fig.add_trace(t)

    title = (f'{RUN_LABELS[traj.run_name]} · {traj.dist.label}'
             f' · {len(traj.ticks)} ticks · {int(np.sum(traj.counts))} detections')
    fig.update_layout(**_layout_for_3d(title, xr, yr, zr))
    fig.write_html(out_path, include_plotlyjs='cdn', full_html=True)
    print(f'  saved: {out_path}')


def plot_3d_multi(scout: Trajectory, follower: Trajectory,
                  handoffs: List[Tuple[int, float]], out_path: str) -> None:
    all_x = np.concatenate([scout.xs, follower.xs])
    all_y = np.concatenate([scout.ys, follower.ys])
    all_z = np.concatenate([scout.zs, follower.zs])
    pad = 30.0
    xr = (float(all_x.min()) - pad, float(all_x.max()) + pad)
    yr = (float(all_y.min()) - pad, float(all_y.max()) + pad)
    zr = (0.0, max(80.0, float(all_z.max()) + 10.0))

    fig = go.Figure()
    for t in build_distribution_traces(scout.dist, xr, yr, zr):
        fig.add_trace(t)

    for t in trajectory_traces(scout, line_color='#2196F3', name_prefix='SCOUT'):
        fig.add_trace(t)
    for t in trajectory_traces(follower, line_color='#FF6F00', name_prefix='FOLLOWER'):
        fig.add_trace(t)

    # Handoff event annotations: line from scout to follower at the broadcast tick
    for tick, target_depth in handoffs:
        sx, sy, sz = scout.xs[tick], scout.ys[tick], scout.zs[tick]
        fx, fy, fz = follower.xs[tick], follower.ys[tick], follower.zs[tick]
        fig.add_trace(go.Scatter3d(
            x=[sx, fx], y=[sy, fy], z=[sz, fz],
            mode='lines+markers',
            line=dict(color='black', width=4, dash='dot'),
            marker=dict(size=5, color='black', symbol='x'),
            name=f'handoff t={tick}  → {target_depth:.1f}m',
            hovertemplate='handoff target=%{text}m<extra></extra>',
            text=[f'{target_depth:.1f}', f'{target_depth:.1f}'],
        ))

    title = (f'{RUN_LABELS["multi_vehicle"]} · {scout.dist.label}'
             f' · scout det={int(np.sum(scout.counts))}'
             f', follower det={int(np.sum(follower.counts))}'
             f', handoffs={len(handoffs)}')
    fig.update_layout(**_layout_for_3d(title, xr, yr, zr))
    fig.write_html(out_path, include_plotlyjs='cdn', full_html=True)
    print(f'  saved: {out_path}')


# ─── Metrics ─────────────────────────────────────────────────────────────────

def compute_metrics(traj: Trajectory) -> dict:
    xs = np.array(traj.xs); ys = np.array(traj.ys); zs = np.array(traj.zs)
    counts = np.array(traj.counts, dtype=float)
    n = len(traj.ticks)

    horiz_path = float(np.sum(np.sqrt(np.diff(xs)**2 + np.diff(ys)**2)))
    vert_path  = float(np.sum(np.abs(np.diff(zs))))

    if traj.dist.kind == 'gaussian':
        zone_top = traj.dist.peak_depth - traj.dist.spread
        zone_bot = traj.dist.peak_depth + traj.dist.spread
    else:
        zone_top = traj.dist.zone_top
        zone_bot = traj.dist.zone_bottom
    in_zone = int(((zs >= zone_top) & (zs <= zone_bot)).sum())

    state_count = defaultdict(int)
    for s in traj.states:
        state_count[s] += 1
    state_frac = {k: v / max(n, 1) for k, v in state_count.items()}

    try:
        from scipy.spatial import ConvexHull
        coverage = float(ConvexHull(np.column_stack([xs, ys])).volume)
    except Exception:
        coverage = float((xs.max() - xs.min()) * (ys.max() - ys.min()))

    total_det = float(np.sum(counts))
    return {
        'total_detections':      total_det,
        'time_in_zone_frac':     in_zone / max(n, 1),
        'horiz_path_m':          horiz_path,
        'vert_path_m':           vert_path,
        'spatial_coverage_m2':   coverage,
        'det_per_horiz_m':       total_det / max(horiz_path, 1),
        'det_per_vert_m':        total_det / max(vert_path, 1),
        'mean_det_depth':        float(np.sum(counts * zs) / total_det) if total_det > 0 else float(np.mean(zs)),
        'first_detection_tick':  float(next((i for i, c in enumerate(counts) if c > 0), n)),
        'state_frac':            state_frac,
    }


def plot_metrics(trajs: Dict[str, Trajectory], dist_name: str, out_path: str) -> None:
    run_order = [r for r in ['adaptive_yoyo', 'spiral',
                             'transect_straight', 'transect_circle', 'transect_spiral',
                             'multi_vehicle'] if r in trajs]
    metrics = {r: compute_metrics(trajs[r]) for r in run_order}
    dist = trajs[run_order[0]].dist

    fig = plt.figure(figsize=(17, 11))
    fig.suptitle(f'Strategy comparison · {dist.label}', fontsize=14, fontweight='bold')

    # 1) Detections by depth
    ax = plt.subplot(2, 3, 1)
    bins = np.linspace(0, 80, 25)
    centres = 0.5 * (bins[:-1] + bins[1:])
    for r in run_order:
        h, _ = np.histogram(trajs[r].zs, bins=bins, weights=trajs[r].counts)
        ax.plot(h, centres, color=RUN_COLORS[r], lw=1.6, label=RUN_LABELS[r])
    if dist.kind == 'gaussian':
        ax.axhspan(dist.peak_depth - dist.spread, dist.peak_depth + dist.spread,
                   color='green', alpha=0.08, label='target zone')
    else:
        ax.axhspan(dist.zone_top, dist.zone_bottom,
                   color='purple', alpha=0.08, label='target zone')
    ax.invert_yaxis()
    ax.set_xlabel('Detections per depth bin')
    ax.set_ylabel('Depth (m)')
    ax.set_title('Where the detections happened')
    ax.legend(fontsize=7)
    ax.grid(True, alpha=0.2)

    # 2) Normalised key scalar metrics
    ax = plt.subplot(2, 3, 2)
    keys   = ['total_detections', 'time_in_zone_frac', 'spatial_coverage_m2', 'det_per_vert_m']
    labels = ['Total det.', 'Time in zone', 'Coverage (m²)', 'Det/vert-m']
    x = np.arange(len(keys))
    width = 0.78 / max(1, len(run_order))
    for i, r in enumerate(run_order):
        maxes = [max(metrics[rr][k] for rr in run_order) for k in keys]
        vals  = [metrics[r][k] / m if m > 0 else 0 for k, m in zip(keys, maxes)]
        ax.bar(x + (i - len(run_order)/2 + 0.5) * width, vals, width,
               color=RUN_COLORS[r], label=RUN_LABELS[r])
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=8, rotation=12)
    ax.set_ylabel('Normalised (max=1)')
    ax.set_title('Key metrics (higher = better)')
    ax.legend(fontsize=7)
    ax.grid(True, axis='y', alpha=0.2)

    # 3) Path-budget (horizontal vs vertical)
    ax = plt.subplot(2, 3, 3)
    x = np.arange(len(run_order))
    h = [metrics[r]['horiz_path_m'] for r in run_order]
    v = [metrics[r]['vert_path_m']  for r in run_order]
    ax.bar(x - 0.18, h, 0.34, color='#1565C0', label='horizontal')
    ax.bar(x + 0.18, v, 0.34, color='#EF6C00', label='vertical')
    ax.set_xticks(x); ax.set_xticklabels([RUN_LABELS[r] for r in run_order],
                                          fontsize=7, rotation=20, ha='right')
    ax.set_ylabel('Path length (m)')
    ax.set_title('Movement budget')
    ax.legend(fontsize=8)
    ax.grid(True, axis='y', alpha=0.2)

    # 4) State-fraction stack
    ax = plt.subplot(2, 3, 4)
    state_order = list(STATE_COLORS.keys())
    bottoms = np.zeros(len(run_order))
    for st in state_order:
        fr = [metrics[r]['state_frac'].get(st, 0.0) for r in run_order]
        ax.bar([RUN_LABELS[r] for r in run_order], fr,
               bottom=bottoms, color=STATE_COLORS[st], label=st)
        bottoms += np.array(fr)
    ax.set_ylabel('Fraction of time')
    ax.set_title('Time per state')
    ax.legend(fontsize=7, loc='upper right')
    ax.tick_params(axis='x', labelsize=7, rotation=20)
    for tick in ax.get_xticklabels():
        tick.set_horizontalalignment('right')

    # 5) Cumulative detections
    ax = plt.subplot(2, 3, 5)
    for r in run_order:
        ax.plot(trajs[r].ticks, np.cumsum(trajs[r].counts),
                color=RUN_COLORS[r], lw=1.5, label=RUN_LABELS[r])
    ax.set_xlabel('Tick (s)')
    ax.set_ylabel('Cumulative detections')
    ax.set_title('Detection accumulation')
    ax.legend(fontsize=7)
    ax.grid(True, alpha=0.2)

    # 6) Depth profile over time
    ax = plt.subplot(2, 3, 6)
    for r in run_order:
        ax.plot(trajs[r].ticks, trajs[r].zs,
                color=RUN_COLORS[r], lw=0.9, label=RUN_LABELS[r])
    if dist.kind == 'gaussian':
        ax.axhspan(dist.peak_depth - dist.spread, dist.peak_depth + dist.spread,
                   color='green', alpha=0.10)
    else:
        ax.axhspan(dist.zone_top, dist.zone_bottom,
                   color='purple', alpha=0.10)
    ax.invert_yaxis()
    ax.set_xlabel('Tick (s)')
    ax.set_ylabel('Depth (m)')
    ax.set_title('Depth profile')
    ax.legend(fontsize=7, loc='upper right')
    ax.grid(True, alpha=0.2)

    plt.tight_layout(rect=[0, 0, 1, 0.96])
    plt.savefig(out_path, dpi=140, bbox_inches='tight')
    plt.close()
    print(f'  saved: {out_path}')


# ─── Adaptive YoYo decision-rationale plot ───────────────────────────────────

def plot_adaptive_yoyo_decision(traj: Trajectory, out_path: str) -> None:
    if not traj.peak:
        return  # no decision data
    t = np.array(traj.ticks)
    z = np.array(traj.zs)
    cnt = np.array(traj.counts, dtype=float)
    sm  = np.array(traj.smoothed)
    pk  = np.array(traj.peak)
    pkd = np.array(traj.peak_depth)
    thr = np.array(traj.threshold)
    states = np.array(traj.states)

    # Locate flip events from state transitions
    flips = []
    for i in range(1, len(states)):
        if states[i] != states[i-1] and {states[i], states[i-1]} == {'YOYO_DESCENDING', 'YOYO_ASCENDING'}:
            flips.append(i)

    fig, axes = plt.subplots(3, 1, figsize=(13, 9), sharex=True)
    fig.suptitle(f'Adaptive YoYo — decision rationale · {traj.dist.label}',
                 fontsize=13, fontweight='bold')

    # Panel A: depth, with peak-depth tracker and flip events
    ax = axes[0]
    desc = states == 'YOYO_DESCENDING'
    asc  = states == 'YOYO_ASCENDING'
    ax.plot(t[desc], z[desc], '.', color=STATE_COLORS['YOYO_DESCENDING'], ms=3, label='descending')
    ax.plot(t[asc],  z[asc],  '.', color=STATE_COLORS['YOYO_ASCENDING'],  ms=3, label='ascending')
    ax.plot(t, pkd, '-', color='#FF5722', lw=1.0, alpha=0.7, label='running peak depth')
    if traj.dist.kind == 'gaussian':
        d = traj.dist
        ax.axhspan(d.peak_depth - d.spread, d.peak_depth + d.spread,
                   color='green', alpha=0.10, label='target zone')
    for ti in flips:
        ax.axvline(t[ti], color='k', lw=0.5, alpha=0.25)
    ax.invert_yaxis()
    ax.set_ylabel('Depth (m)')
    ax.set_title('A. Depth (state-coloured) + running peak-depth tracker, with flip events')
    ax.legend(fontsize=8, loc='upper right')
    ax.grid(True, alpha=0.2)

    # Panel B: raw count, smoothed signal, running peak, peak_fraction * peak threshold
    ax = axes[1]
    ax.bar(t, cnt, width=1.0, color='#E8A87C', alpha=0.5, label='raw sensor count')
    ax.plot(t, sm,  '-', color='#1565C0', lw=1.4, label='smoothed signal (median + MA)')
    ax.plot(t, pk,  '-', color='#7B1FA2', lw=1.4, label='running peak (reset on flip)')
    ax.plot(t, thr, '--', color='#C62828', lw=1.2, label='flip threshold = peak × peak_fraction')
    # Shade where smoothed < threshold (would trigger a flip)
    edge = sm < thr
    ax.fill_between(t, 0, ax.get_ylim()[1] if ax.get_ylim()[1] > 0 else 1,
                    where=edge, color='red', alpha=0.06,
                    transform=ax.get_xaxis_transform(), label='smoothed < threshold')
    for ti in flips:
        ax.axvline(t[ti], color='k', lw=0.5, alpha=0.25)
    ax.set_ylabel('Sensor signal')
    ax.set_title('B. Smoothed signal vs flip threshold — flips fire when smoothed crosses below threshold (or hits depth limit)')
    ax.legend(fontsize=8, loc='upper right')
    ax.grid(True, alpha=0.2)

    # Panel C: pitch command coloured by state
    ax = axes[2]
    # Reconstruct pitch from state
    pitch = np.where(desc, -1.0, np.where(asc, +1.0, 0.0))
    ax.plot(t, pitch, color='#37474F', lw=1.0)
    ax.fill_between(t, 0, pitch, where=pitch < 0,
                    color=STATE_COLORS['YOYO_DESCENDING'], alpha=0.3, label='descend')
    ax.fill_between(t, 0, pitch, where=pitch > 0,
                    color=STATE_COLORS['YOYO_ASCENDING'], alpha=0.3, label='ascend')
    for ti in flips:
        ax.axvline(t[ti], color='k', lw=0.5, alpha=0.25)
    ax.set_xlabel('Tick (s)')
    ax.set_ylabel('Pitch command (sign)')
    ax.set_title(f'C. Pitch command — {len(flips)} flips over {len(t)} ticks')
    ax.set_yticks([-1, 0, 1])
    ax.set_yticklabels(['−pitch_angle\n(descend)', '0', '+pitch_angle\n(ascend)'])
    ax.legend(fontsize=8, loc='upper right')
    ax.grid(True, alpha=0.2)

    plt.tight_layout(rect=[0, 0, 1, 0.96])
    plt.savefig(out_path, dpi=140, bbox_inches='tight')
    plt.close()
    print(f'  saved: {out_path}')


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description='3D trajectory visualiser')
    ap.add_argument('--ticks', type=int, default=1500,
                    help='ticks per run (default 1500 ≈ 25 min sim time)')
    ap.add_argument('--out',   default='sim_3d_results', help='parent output directory')
    ap.add_argument('--no-timestamp', action='store_true',
                    help='write into --out directly without a timestamped subdir')
    ap.add_argument('--no-multi', action='store_true',
                    help='skip multi-vehicle simulation')
    args = ap.parse_args()

    parent = os.path.abspath(args.out)
    if args.no_timestamp:
        out = parent
    else:
        stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        out = os.path.join(parent, stamp)
    os.makedirs(out, exist_ok=True)

    cfg = make_base_cfg()
    run_names = ['adaptive_yoyo', 'spiral',
                 'transect_straight', 'transect_circle', 'transect_spiral']
    dist_keys = ['krill_baseline', 'sparse_sipho']

    print(f'\n3D trajectory visualisation — ticks={args.ticks}, output={out}')

    summary = []
    for dk in dist_keys:
        dist = DISTRIBUTIONS[dk]
        print(f'\n[distribution] {dist.label}')
        trajs: Dict[str, Trajectory] = {}

        for r in run_names:
            print(f'  simulating {r}...')
            traj = simulate(r, copy.deepcopy(cfg), dist, args.ticks)
            trajs[r] = traj
            plot_3d_single(traj, os.path.join(out, f'trajectory_{r}_{dist.name}.html'))
            m = compute_metrics(traj)
            summary.append({'run': r, 'vehicle': 'V1', 'distribution': dist.name,
                            **{k: v for k, v in m.items() if k != 'state_frac'}})

        if not args.no_multi:
            print(f'  simulating multi_vehicle...')
            scout, follower, handoffs = simulate_multi_vehicle(
                copy.deepcopy(cfg), dist, args.ticks)
            plot_3d_multi(scout, follower, handoffs,
                          os.path.join(out, f'trajectory_multi_vehicle_{dist.name}.html'))
            # For aggregate metrics we treat the *follower* as the "multi_vehicle"
            # row (it's the variant that's expected to spend time at the hotspot)
            # but write both vehicles into the summary CSV.
            ms = compute_metrics(scout)
            mf = compute_metrics(follower)
            summary.append({'run': 'multi_vehicle', 'vehicle': 'scout', 'distribution': dist.name,
                            **{k: v for k, v in ms.items() if k != 'state_frac'}})
            summary.append({'run': 'multi_vehicle', 'vehicle': 'follower', 'distribution': dist.name,
                            **{k: v for k, v in mf.items() if k != 'state_frac'}})
            # Combine into trajs map for comparison plot (treat follower as the multi entry)
            trajs['multi_vehicle'] = follower
            with open(os.path.join(out, f'handoffs_{dist.name}.csv'), 'w') as f:
                f.write('tick,target_depth_m\n')
                for tick, depth in handoffs:
                    f.write(f'{tick},{depth:.2f}\n')

        plot_metrics(trajs, dist.name,
                     os.path.join(out, f'metrics_comparison_{dist.name}.png'))
        plot_adaptive_yoyo_decision(trajs['adaptive_yoyo'],
                                    os.path.join(out, f'decisions_adaptive_yoyo_{dist.name}.png'))

    csv_path = os.path.join(out, 'metrics_table.csv')
    with open(csv_path, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0].keys()))
        w.writeheader()
        for row in summary:
            w.writerow({k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items()})
    print(f'\n  saved: {csv_path}')

    print('\n' + '─' * 112)
    print(f"{'run':<20} {'veh':<10} {'dist':<18} {'det':>6} {'in_zone':>8} "
          f"{'horiz_m':>9} {'vert_m':>8} {'cov_m²':>9} {'det/h_m':>8}")
    print('─' * 112)
    for r in summary:
        print(f"{r['run']:<20} {r['vehicle']:<10} {r['distribution']:<18} "
              f"{r['total_detections']:>6.0f} {r['time_in_zone_frac']:>8.2f} "
              f"{r['horiz_path_m']:>9.0f} {r['vert_path_m']:>8.0f} "
              f"{r['spatial_coverage_m2']:>9.0f} {r['det_per_horiz_m']:>8.3f}")
    print('─' * 112)
    print(f"\nDone. Open the .html files in {out}/ in a browser.")


if __name__ == '__main__':
    main()
