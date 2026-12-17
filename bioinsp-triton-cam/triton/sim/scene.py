"""
Midwater scene: krill and marine-snow particles inside a viewing volume in front of the rig.

Viewing volume
--------------
A frustum slab in the rig frame: normalized coordinates (u = x/z, v = y/z) span the field of
view of every rig camera plus a margin, and depth z spans [z_near, z_far]. The slab is chosen so
the volume-weighted mean depth equals `range_mean_m` (objects are uniform in volume, so depth has
pdf ~ z^2). Objects advect with a drift + swim velocity; anything leaving the volume re-enters
on the upstream face (see ViewVolume.recycle), so the density stays uniform.

Krill count
-----------
The krill count is known exactly at every step: target(t) = round(density(t) * volume), where
density(t) = density_per_m3 * schedule_scale(t). Krill are added/removed to match the target;
newcomers fade in and leavers fade out over `fade_s` (leavers are no longer counted).
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .rig import Rig

N_TRAITS = 6


# --- schedule ----------------------------------------------------------------------------

class DensitySchedule:
    """
    Systematic density multiplier over time. Every periodic type averages 1.0 over a period,
    so the configured density_per_m3 is the long-run average density.

      constant:  1
      sine:      1 + A sin(2 pi t / P)
      square:    1 + A for the first half period, 1 - A for the second
      ramp:      sawtooth from 1 - A to 1 + A over each period
      triangle:  1 - A -> 1 + A -> 1 - A over each period
      steps:     explicit list of multipliers, each held for step_s, cycling
    """

    TYPES = ('constant', 'sine', 'square', 'ramp', 'triangle', 'steps')

    def __init__(self, cfg: Dict[str, Any]):
        self.type = cfg.get('type', 'constant')
        if self.type not in self.TYPES:
            raise ValueError(f"schedule.type must be one of {self.TYPES}, got {self.type!r}")
        self.period = float(cfg.get('period_s', 120.0))
        self.amplitude = float(cfg.get('amplitude', 0.5))
        self.steps = [float(s) for s in cfg.get('steps', [0.5, 1.0, 1.5])]
        self.step_s = float(cfg.get('step_s', 30.0))
        if self.type in ('sine', 'square', 'ramp', 'triangle') and not 0.0 <= self.amplitude <= 1.0:
            raise ValueError("schedule.amplitude must be within [0, 1]")

    def scale(self, t: float) -> float:
        if self.type == 'constant':
            return 1.0
        if self.type == 'steps':
            return self.steps[int(t // self.step_s) % len(self.steps)]
        phase = (t / self.period) % 1.0
        a = self.amplitude
        if self.type == 'sine':
            return 1.0 + a * math.sin(2 * math.pi * phase)
        if self.type == 'square':
            return 1.0 + a if phase < 0.5 else 1.0 - a
        if self.type == 'ramp':
            return 1.0 - a + 2 * a * phase
        return 1.0 - a + 4 * a * (phase if phase < 0.5 else 1.0 - phase)   # triangle


# --- volume ------------------------------------------------------------------------------

def _mean_depth(z0: float, z1: float) -> float:
    """Mean depth of a frustum slab (pdf ~ z^2 on [z0, z1])."""
    return 0.75 * (z1 ** 4 - z0 ** 4) / (z1 ** 3 - z0 ** 3)


@dataclass
class ViewVolume:
    u_range: Tuple[float, float]
    v_range: Tuple[float, float]
    z_range: Tuple[float, float]

    @property
    def volume(self) -> float:
        (u0, u1), (v0, v1), (z0, z1) = self.u_range, self.v_range, self.z_range
        return (u1 - u0) * (v1 - v0) * (z1 ** 3 - z0 ** 3) / 3.0

    @classmethod
    def for_rig(cls, rig: Rig, range_mean: float, range_depth: float, margin: float) -> 'ViewVolume':
        # Solve z_near so that the slab [z_near, z_near + depth] has the requested mean depth.
        lo, hi = 1e-3, range_mean
        if _mean_depth(lo, lo + range_depth) > range_mean:
            raise ValueError(f"range_depth_m={range_depth} too thick for range_mean_m={range_mean}")
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if _mean_depth(mid, mid + range_depth) < range_mean:
                lo = mid
            else:
                hi = mid
        z0 = 0.5 * (lo + hi)
        z1 = z0 + range_depth
        # FOV union over cameras: every camera's undistorted border, shifted by its offset
        # from the rig origin at the nearest depth (the worst case), plus a fractional margin.
        us, vs = [], []
        for cam in rig.cameras.values():
            ab = cam.image_bounds_normalized()
            # camera-frame rays at z0 -> rig frame (cameras are near-parallel to the rig axes)
            pts_cam = np.concatenate([ab * z0, np.full((len(ab), 1), z0)], 1)
            pts_rig = (pts_cam - cam.t) @ cam.R
            us.append(pts_rig[:, 0] / pts_rig[:, 2])
            vs.append(pts_rig[:, 1] / pts_rig[:, 2])
        u, v = np.concatenate(us), np.concatenate(vs)
        mu, mv = margin * (u.max() - u.min()), margin * (v.max() - v.min())
        return cls((u.min() - mu, u.max() + mu), (v.min() - mv, v.max() + mv), (z0, z1))

    def sample(self, rng: np.random.Generator, n: int) -> np.ndarray:
        z0, z1 = self.z_range
        z = np.cbrt(rng.uniform(z0 ** 3, z1 ** 3, n))   # pdf ~ z^2 -> uniform in volume
        u = rng.uniform(*self.u_range, n)
        v = rng.uniform(*self.v_range, n)
        return np.stack([u * z, v * z, z], 1)

    def inside(self, X: np.ndarray) -> np.ndarray:
        z = X[:, 2]
        with np.errstate(divide='ignore', invalid='ignore'):
            u, v = X[:, 0] / z, X[:, 1] / z
        (u0, u1), (v0, v1), (z0, z1) = self.u_range, self.v_range, self.z_range
        return (z >= z0) & (z <= z1) & (u >= u0) & (u <= u1) & (v >= v0) & (v <= v1)

    def recycle(self, X: np.ndarray, rng: np.random.Generator, flow_z: float) -> np.ndarray:
        """
        Flow-through boundaries: objects that left the volume re-enter on the upstream face
        (far face when water approaches the rig) at uniform (u, v), which keeps the density
        uniform at every depth. Periodic wrapping in (u, v) does not: approaching water pushes
        everything radially outward, so wrapped objects pile up in the off-screen margins.
        With no axial flow, leavers are resampled uniformly in the volume.
        """
        out = ~self.inside(X)
        n = int(np.count_nonzero(out))
        if n == 0:
            return X
        X = X.copy()
        if abs(flow_z) < 1e-9:
            X[out] = self.sample(rng, n)
            return X
        z0, z1 = self.z_range
        z = np.full(n, z1 if flow_z < 0 else z0)
        u = rng.uniform(*self.u_range, n)
        v = rng.uniform(*self.v_range, n)
        X[out] = np.stack([u * z, v * z, z], 1)
        return X


# --- populations -------------------------------------------------------------------------

def _random_rotations(rng: np.random.Generator, n: int, max_pitch_deg: float) -> np.ndarray:
    """Body-to-rig rotations: free yaw about the vertical (y) axis, limited pitch, free roll."""
    yaw = rng.uniform(-np.pi, np.pi, n)
    pitch = np.radians(rng.uniform(-max_pitch_deg, max_pitch_deg, n))
    roll = rng.uniform(-np.pi, np.pi, n)
    cy, sy = np.cos(yaw), np.sin(yaw)
    cp, sp = np.cos(pitch), np.sin(pitch)
    cr, sr = np.cos(roll), np.sin(roll)
    o, z = np.ones(n), np.zeros(n)
    Ry = np.stack([np.stack([cy, z, sy], -1), np.stack([z, o, z], -1), np.stack([-sy, z, cy], -1)], 1)
    Rz = np.stack([np.stack([cp, -sp, z], -1), np.stack([sp, cp, z], -1), np.stack([z, z, o], -1)], 1)
    Rx = np.stack([np.stack([o, z, z], -1), np.stack([z, cr, -sr], -1), np.stack([z, sr, cr], -1)], 1)
    return Ry @ Rz @ Rx


class Population:
    """A set of objects with position, velocity, size, orientation, and fade state."""

    def __init__(self):
        self.ids = np.zeros(0, dtype=np.int64)
        self.pos = np.zeros((0, 3))
        self.vel = np.zeros((0, 3))
        self.size = np.zeros(0)            # m (krill: length; particles: diameter)
        self.rot = np.zeros((0, 3, 3))     # body -> rig
        self.alpha = np.zeros(0)           # fade 0..1
        self.leaving = np.zeros(0, dtype=bool)
        self.traits = np.zeros((0, N_TRAITS))     # per-object appearance draws, U[0, 1)
        self.next_id = 0

    def __len__(self):
        return len(self.ids)

    def add(self, pos, vel, size, rot, alpha, traits):
        n = len(pos)
        self.ids = np.concatenate([self.ids, np.arange(self.next_id, self.next_id + n)])
        self.next_id += n
        self.pos = np.concatenate([self.pos, pos])
        self.vel = np.concatenate([self.vel, vel])
        self.size = np.concatenate([self.size, size])
        self.rot = np.concatenate([self.rot, rot])
        self.alpha = np.concatenate([self.alpha, alpha])
        self.leaving = np.concatenate([self.leaving, np.zeros(n, dtype=bool)])
        self.traits = np.concatenate([self.traits, traits])

    def keep(self, mask: np.ndarray):
        for name in ('ids', 'pos', 'vel', 'size', 'rot', 'alpha', 'leaving', 'traits'):
            setattr(self, name, getattr(self, name)[mask])

    @property
    def counted(self) -> np.ndarray:
        return ~self.leaving


def _lognormal(rng: np.random.Generator, mean: float, cv: float, n: int) -> np.ndarray:
    """Lognormal samples with the given arithmetic mean and coefficient of variation."""
    if cv <= 0:
        return np.full(n, mean)
    s2 = math.log(1 + cv * cv)
    return rng.lognormal(math.log(mean) - 0.5 * s2, math.sqrt(s2), n)


class Scene:
    def __init__(self, rig: Rig, cfg: Dict[str, Any], seed: Optional[int] = None):
        self.cfg = cfg
        self.rng = np.random.default_rng(seed)
        vol = cfg.get('volume', {})
        self.volume = ViewVolume.for_rig(rig, float(vol.get('range_mean_m', 0.3)),
                                         float(vol.get('range_depth_m', 0.2)),
                                         float(vol.get('margin', 0.1)))
        self.krill_cfg = cfg.get('krill', {})
        self.particle_cfg = cfg.get('particles', {})
        self.schedule = DensitySchedule(self.krill_cfg.get('schedule', {}))
        self.flow = np.asarray(cfg.get('flow_mps', [0.0, 0.0, 0.0]), dtype=np.float64)
        self.fade_s = float(self.krill_cfg.get('fade_s', 1.0))
        self.t = 0.0
        self.krill = Population()
        self.particles = Population()
        self.target_krill = self._target_krill(0.0)
        self._spawn_krill(self.target_krill, alpha=1.0)
        n_particles = int(round(float(self.particle_cfg.get('density_per_m3', 0.0)) * self.volume.volume))
        self._spawn_particles(self.particles, self.volume, self.particle_cfg, n_particles)
        # Bokeh: particles just outside the dome, far out of focus (yellowish discs in real frames).
        self.bokeh_cfg = cfg.get('bokeh', {})
        z0, z1 = self.bokeh_cfg.get('z_range_m', [0.05, 0.15])
        self.bokeh_volume = ViewVolume(self.volume.u_range, self.volume.v_range, (float(z0), float(z1)))
        self.bokeh = Population()
        n_bokeh = int(round(float(self.bokeh_cfg.get('density_per_m3', 0.0)) * self.bokeh_volume.volume))
        self._spawn_particles(self.bokeh, self.bokeh_volume, self.bokeh_cfg, n_bokeh)
        self.large_length_px = float(cfg.get('truth', {}).get('large_length_px', 150.0))

    # --- spawning ---

    def _target_krill(self, t: float) -> int:
        density = float(self.krill_cfg.get('density_per_m3', 0.0)) * self.schedule.scale(t)
        return max(0, int(round(density * self.volume.volume)))

    def _spawn_krill(self, n: int, alpha: float):
        if n <= 0:
            return
        kc, rng = self.krill_cfg, self.rng
        length = _lognormal(rng, float(kc.get('length_mean_mm', 20.0)) / 1000.0,
                            float(kc.get('length_cv', 0.2)), n)
        rot = _random_rotations(rng, n, float(kc.get('max_pitch_deg', 35.0)))
        swim = float(kc.get('swim_speed_mps', 0.03))
        heading = rot[:, :, 0]                                  # body +x = head direction
        vel = heading * swim * rng.uniform(0.5, 1.5, (n, 1))
        self.krill.add(self.volume.sample(rng, n), vel, length, rot,
                       np.full(n, alpha), rng.random((n, N_TRAITS)))

    def _spawn_particles(self, pop: Population, volume: ViewVolume, pc: Dict[str, Any], n: int):
        if n <= 0:
            return
        rng = self.rng
        size = _lognormal(rng, float(pc.get('size_mean_mm', 0.6)) / 1000.0,
                          float(pc.get('size_cv', 0.6)), n)
        rot = _random_rotations(rng, n, 90.0)
        sink = float(pc.get('sink_speed_mps', 0.002))
        vel = np.tile([0.0, sink, 0.0], (n, 1)) + rng.normal(0, sink, (n, 3))
        pop.add(volume.sample(rng, n), vel, size, rot,
                           np.ones(n), rng.random((n, N_TRAITS)))

    # --- stepping ---

    def step(self, dt: float):
        self.t += dt
        for pop, volume in ((self.krill, self.volume), (self.particles, self.volume),
                            (self.bokeh, self.bokeh_volume)):
            if len(pop):
                pop.pos = volume.recycle(pop.pos + (pop.vel + self.flow) * dt, self.rng, self.flow[2])

        # Fade: newcomers ramp up, leavers ramp down and are dropped at zero.
        k = self.krill
        rate = dt / self.fade_s if self.fade_s > 0 else 1.0
        k.alpha = np.where(k.leaving, k.alpha - rate, np.minimum(1.0, k.alpha + rate))
        k.keep(k.alpha > 0)

        # Match the counted population to the schedule.
        self.target_krill = self._target_krill(self.t)
        diff = self.target_krill - int(np.count_nonzero(k.counted))
        if diff > 0:
            # Re-admit fading-out krill first (avoids churn), then spawn the remainder.
            leaving = np.flatnonzero(k.leaving)[:diff]
            k.leaving[leaving] = False
            self._spawn_krill(diff - len(leaving), alpha=0.0 if self.fade_s > 0 else 1.0)
        elif diff < 0:
            staying = np.flatnonzero(k.counted)
            k.leaving[self.rng.choice(staying, -diff, replace=False)] = True

    # --- truth ---

    def truth(self, rig: Rig, include_objects: bool = False) -> Dict[str, Any]:
        k = self.krill
        counted = k.counted
        out: Dict[str, Any] = {
            't': round(self.t, 6),
            'density_scale': self.schedule.scale(self.t),
            'krill_density_per_m3': self.target_krill / self.volume.volume,
            'krill_in_volume': int(np.count_nonzero(counted)),
            'krill_target': self.target_krill,
            'particles_in_volume': len(self.particles),
            'volume_m3': self.volume.volume,
            'krill_mean_range_m': float(np.linalg.norm(k.pos[counted], axis=1).mean()) if counted.any() else None,
            'krill_mean_length_mm': float(k.size[counted].mean() * 1000) if counted.any() else None,
            'krill_visible': {},
            # In view with apparent length >= truth.large_length_px: on real frames the detector
            # only finds these (near) krill, so this is the fairer reference for detection counts.
            'krill_visible_large': {},
            'large_length_px': self.large_length_px,
        }
        for key, cam in rig.cameras.items():
            uv, z, valid = cam.project(k.pos)
            vis = cam.in_image(uv, valid) & counted
            out['krill_visible'][cam.name] = int(np.count_nonzero(vis))
            with np.errstate(invalid='ignore', divide='ignore'):
                large = vis & (cam.fx * k.size / z >= self.large_length_px)
            out['krill_visible_large'][cam.name] = int(np.count_nonzero(large))
        if include_objects:
            objs: List[Dict[str, Any]] = []
            for i in range(len(k)):
                objs.append({'id': int(k.ids[i]), 'pos_m': [round(float(c), 5) for c in k.pos[i]],
                             'length_mm': round(float(k.size[i] * 1000), 3),
                             'counted': bool(counted[i]), 'alpha': round(float(k.alpha[i]), 3)})
            out['krill'] = objs
        return out
