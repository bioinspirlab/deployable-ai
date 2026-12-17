"""
Stereo camera rig model loaded from a calibration file (calibration/rig_used.json).

Rig file conventions (OpenCV stereoCalibrate):
- K1/D1 and K3/D3 are the intrinsics / distortion (k1, k2, p1, p2, k3) of rig cameras 1 and 3.
- R, T map camera-1 coordinates into camera-3 coordinates: X3 = R @ X1 + T, with T in mm.
- dome: concentric spherical dome port. The entrance pupil sits pupil_offset_mm in front of
  the dome centre along the optical axis (0 = centred, in which case the dome does not bend
  rays and the in-air intrinsics hold in water).

All simulator geometry is in metres in the "rig" frame: camera-1 axes (x right, y down,
z forward) with the origin at the midpoint between the two camera centres.
"""

import json
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import cv2
import numpy as np


@dataclass
class Dome:
    inner_radius: float   # m
    outer_radius: float   # m
    n_dome: float
    n_inside: float
    n_water: float
    pupil_offset: float   # m, pupil in front of the dome centre along +z

    @property
    def is_neutral(self) -> bool:
        return abs(self.pupil_offset) < 1e-9


def _refract(i: np.ndarray, n: np.ndarray, eta: float) -> np.ndarray:
    """Snell refraction of unit rays i through unit normals n (n points against i)."""
    cosi = -np.sum(n * i, axis=-1, keepdims=True)
    k = 1.0 - eta ** 2 * (1.0 - cosi ** 2)
    t = eta * i + (eta * cosi - np.sqrt(np.clip(k, 0.0, None))) * n
    return t / np.linalg.norm(t, axis=-1, keepdims=True)


def _hit_sphere(o: np.ndarray, d: np.ndarray, c: np.ndarray, r: float) -> np.ndarray:
    """Far intersection of rays o + s*d with a sphere (rays start inside it)."""
    oc = o - c
    b = np.sum(oc * d, axis=-1, keepdims=True)
    cc = np.sum(oc * oc, axis=-1, keepdims=True) - r * r
    s = -b + np.sqrt(np.clip(b * b - cc, 0.0, None))
    return o + s * d


class RigCamera:
    """One camera of the rig: pose in the rig frame + pinhole/distortion + dome refraction."""

    def __init__(self, name: str, K: np.ndarray, D: np.ndarray,
                 R_cam_rig: np.ndarray, t_cam_rig: np.ndarray,
                 image_size: Tuple[int, int], dome: Optional[Dome]):
        self.name = name
        self.K = np.asarray(K, dtype=np.float64)
        self.D = np.asarray(D, dtype=np.float64).ravel()
        self.R = np.asarray(R_cam_rig, dtype=np.float64)    # X_cam = R @ X_rig + t
        self.t = np.asarray(t_cam_rig, dtype=np.float64).ravel()
        self.width, self.height = int(image_size[0]), int(image_size[1])
        self.dome = dome
        self.fx, self.fy = self.K[0, 0], self.K[1, 1]
        self.cx, self.cy = self.K[0, 2], self.K[1, 2]
        self.center_rig = -self.R.T @ self.t
        # Radial distortion is non-monotonic beyond the field of view; reject points past the
        # image corners so off-screen objects can never fold back into the frame.
        self.max_norm_radius = 1.05 * float(np.max(np.linalg.norm(self.image_bounds_normalized(), axis=1)))

    def image_bounds_normalized(self) -> np.ndarray:
        """Undistorted normalized coordinates of points around the image border (N x 2)."""
        w, h = self.width - 1, self.height - 1
        xs, ys = np.linspace(0, w, 33), np.linspace(0, h, 23)
        border = np.concatenate([
            np.stack([xs, np.zeros_like(xs)], 1), np.stack([xs, np.full_like(xs, h)], 1),
            np.stack([np.zeros_like(ys), ys], 1), np.stack([np.full_like(ys, w), ys], 1)])
        und = cv2.undistortPoints(border.reshape(-1, 1, 2).astype(np.float64), self.K, self.D)
        return und.reshape(-1, 2)

    # --- dome ---------------------------------------------------------------------------

    def _trace_dome(self, d: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """Trace unit camera rays from the pupil out through the dome: (origin, direction) in water."""
        dome = self.dome
        c = np.array([0.0, 0.0, -dome.pupil_offset])
        o = np.zeros_like(d)
        p1 = _hit_sphere(o, d, c, dome.inner_radius)
        n1 = (p1 - c) / dome.inner_radius
        d1 = _refract(d, -n1, dome.n_inside / dome.n_dome)
        p2 = _hit_sphere(p1, d1, c, dome.outer_radius)
        n2 = (p2 - c) / dome.outer_radius
        d2 = _refract(d1, -n2, dome.n_dome / dome.n_water)
        return p2, d2

    def _normalized_through_dome(self, P: np.ndarray, iterations: int = 6) -> np.ndarray:
        """Solve for the in-air normalized coords whose refracted ray passes through P (camera frame)."""
        ab = P[:, :2] / P[:, 2:3]

        def residual(ab_):
            d = np.concatenate([ab_, np.ones((len(ab_), 1))], 1)
            d /= np.linalg.norm(d, axis=1, keepdims=True)
            o, w = self._trace_dome(d)
            q = P - o
            return w[:, :2] / w[:, 2:3] - q[:, :2] / q[:, 2:3]

        eps = 1e-6
        for _ in range(iterations):
            r = residual(ab)
            J = np.empty((len(ab), 2, 2))
            for j in range(2):
                step = np.zeros(2)
                step[j] = eps
                J[:, :, j] = (residual(ab + step) - r) / eps
            ab = ab - np.linalg.solve(J, r[:, :, None])[:, :, 0]
        return ab

    # --- projection ---------------------------------------------------------------------

    def to_camera(self, X_rig: np.ndarray) -> np.ndarray:
        return X_rig @ self.R.T + self.t

    def project(self, X_rig: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """
        Project rig-frame points (N x 3, m) to distorted pixels.

        Returns (pixels N x 2, depth N in camera z, valid N bool). Points behind the camera or
        outside the calibrated field of view are marked invalid.
        """
        P = self.to_camera(np.atleast_2d(X_rig))
        z = P[:, 2]
        valid = z > 0.02
        uv = np.full((len(P), 2), np.nan)
        if not np.any(valid):
            return uv, z, valid
        Pv = P[valid]
        if self.dome is not None and not self.dome.is_neutral:
            ab = self._normalized_through_dome(Pv)
        else:
            ab = Pv[:, :2] / Pv[:, 2:3]
        x, y = ab[:, 0], ab[:, 1]
        r2 = x * x + y * y
        k1, k2, p1, p2, k3 = (list(self.D) + [0.0] * 5)[:5]
        radial = 1 + k1 * r2 + k2 * r2 ** 2 + k3 * r2 ** 3
        xd = x * radial + 2 * p1 * x * y + p2 * (r2 + 2 * x * x)
        yd = y * radial + p1 * (r2 + 2 * y * y) + 2 * p2 * x * y
        uv[valid] = np.stack([self.fx * xd + self.cx, self.fy * yd + self.cy], 1)
        in_fov = np.sqrt(r2) <= self.max_norm_radius
        valid_idx = np.flatnonzero(valid)
        valid[valid_idx[~in_fov]] = False
        uv[~valid] = np.nan
        return uv, z, valid

    def in_image(self, uv: np.ndarray, valid: np.ndarray) -> np.ndarray:
        with np.errstate(invalid='ignore'):
            return (valid & (uv[:, 0] >= 0) & (uv[:, 0] <= self.width - 1)
                    & (uv[:, 1] >= 0) & (uv[:, 1] <= self.height - 1))


class Rig:
    """The stereo rig: rig cameras keyed by calibration index ('1', '3')."""

    def __init__(self, cameras: Dict[str, RigCamera], image_size: Tuple[int, int]):
        self.cameras = cameras
        self.image_size = image_size

    @property
    def baseline(self) -> float:
        c = [cam.center_rig for cam in self.cameras.values()]
        return float(np.linalg.norm(c[0] - c[-1]))


def load_rig(path: str) -> Rig:
    with open(path, 'r') as f:
        cal = json.load(f)
    image_size = tuple(cal['image_size'])
    dome = None
    if 'dome' in cal:
        dc = cal['dome']
        dome = Dome(inner_radius=dc['inner_radius_mm'] / 1000.0,
                    outer_radius=dc['outer_radius_mm'] / 1000.0,
                    n_dome=dc['n_dome'], n_inside=dc['n_inside'], n_water=dc['n_water'],
                    pupil_offset=dc.get('pupil_offset_mm', 0.0) / 1000.0)

    R13 = np.asarray(cal['R'], dtype=np.float64)
    T13 = np.asarray(cal['T'], dtype=np.float64).ravel() / 1000.0   # mm -> m
    # Rig origin = midpoint of the camera centres, expressed in camera-1 coordinates.
    c3_in_1 = -R13.T @ T13
    mid = 0.5 * c3_in_1
    poses = {
        '1': (np.eye(3), mid),                   # X1 = X_rig + mid
        '3': (R13, R13 @ mid + T13),             # X3 = R (X_rig + mid) + T
    }
    cameras = {}
    for key, (R, t) in poses.items():
        if f'K{key}' not in cal:
            continue
        cameras[key] = RigCamera(f'cam{key}', cal[f'K{key}'], cal[f'D{key}'], R, t, image_size, dome)
    return Rig(cameras, image_size)
