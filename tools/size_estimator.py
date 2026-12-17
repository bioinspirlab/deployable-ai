#!/usr/bin/env python3

from __future__ import annotations

import itertools
import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import cv2

# ──────────────────────────────────────────────────────────────────────────────
#  Data classes
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class CameraConfig:
    """Calibrated camera: intrinsics + world-to-camera pose."""
    name: str
    K: np.ndarray                    # 3×3 intrinsics
    R: np.ndarray                    # 3×3 world→camera rotation
    t: np.ndarray                    # 3-vector world→camera translation
    image_size: Tuple[int, int]      # (width, height) in pixels

    @property
    def P(self) -> np.ndarray:
        """3×4 projection matrix x_pix_homog = P @ X_world_homog."""
        return self.K @ np.hstack([self.R, self.t.reshape(3, 1)])

    @property
    def center(self) -> np.ndarray:
        """Camera centre in world coords."""
        return -self.R.T @ self.t

    @property
    def fx(self) -> float:
        return float(self.K[0, 0])

    @property
    def fy(self) -> float:
        return float(self.K[1, 1])

    def project(self, X_world: np.ndarray) -> np.ndarray:
        """Project an Nx3 array (or single 3-vector) of world points → Nx2 pixels."""
        X = np.atleast_2d(X_world)
        Xh = np.hstack([X, np.ones((len(X), 1))])
        xh = (self.P @ Xh.T).T
        return xh[:, :2] / xh[:, 2:3]


@dataclass
class BBox:
    """Axis-aligned 2D bounding box, pixel coords (top-left origin)."""
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def w(self) -> float: return self.x2 - self.x1
    @property
    def h(self) -> float: return self.y2 - self.y1
    @property
    def cx(self) -> float: return 0.5 * (self.x1 + self.x2)
    @property
    def cy(self) -> float: return 0.5 * (self.y1 + self.y2)
    @property
    def center(self) -> np.ndarray:
        return np.array([self.cx, self.cy], dtype=float)


@dataclass
class Detection:
    camera_name: str
    bbox: BBox
    class_name: Optional[str] = None
    confidence: float = 1.0


@dataclass
class SizeEstimate:
    primary_camera: str
    bbox: BBox
    position_world: np.ndarray        # 3D centroid in world frame (NaNs if failed)
    range_m: float                    # depth from primary camera (Z in cam frame)
    width_m: float
    height_m: float
    diagonal_m: float
    num_views_used: int               # 1 (failed), 2 (stereo), 3 (trifocal)
    match_score: float                # mean NCC across matched partner views
    class_name: Optional[str] = None


# ──────────────────────────────────────────────────────────────────────────────
#  Multi-view geometry helpers
# ──────────────────────────────────────────────────────────────────────────────


def fundamental_matrix(c_from: CameraConfig, c_to: CameraConfig) -> np.ndarray:
    """Fundamental matrix F: x_to^T F x_from = 0 for point correspondences."""
    R12 = c_to.R @ c_from.R.T
    t12 = c_to.t - R12 @ c_from.t
    tx = np.array([[0.0, -t12[2],  t12[1]],
                   [t12[2], 0.0, -t12[0]],
                   [-t12[1], t12[0], 0.0]])
    E = tx @ R12
    return np.linalg.inv(c_to.K).T @ E @ np.linalg.inv(c_from.K)


def epipolar_line(F: np.ndarray, pt_src: np.ndarray) -> np.ndarray:
    """Line [a,b,c] in destination image: ax + by + c = 0."""
    return F @ np.array([pt_src[0], pt_src[1], 1.0])


def point_line_distance_px(pt: np.ndarray, line: np.ndarray) -> float:
    a, b, c = line
    denom = max(1e-12, float(np.hypot(a, b)))
    return abs(a * pt[0] + b * pt[1] + c) / denom


def triangulate_dlt(obs: Sequence[Tuple[CameraConfig, np.ndarray]]) -> np.ndarray:
    """
    DLT triangulation from N (camera, pixel) observations.

    Each view contributes two constraints  u_i (P_i row3) − P_i row1 = 0,
                                            v_i (P_i row3) − P_i row2 = 0.
    Stack into A (2N × 4) and solve A X = 0 via SVD.  Returns X (3,).
    """
    rows = []
    for cam, pt in obs:
        P = cam.P
        u, v = float(pt[0]), float(pt[1])
        rows.append(u * P[2] - P[0])
        rows.append(v * P[2] - P[1])
    A = np.vstack(rows)
    _, _, Vt = np.linalg.svd(A)
    X = Vt[-1]
    if abs(X[3]) < 1e-12:
        return np.full(3, np.nan)
    return X[:3] / X[3]


# ──────────────────────────────────────────────────────────────────────────────
#  Cross-camera bbox matching (epipolar-gated NCC)
# ──────────────────────────────────────────────────────────────────────────────


def _safe_crop(img: np.ndarray, bbox: BBox) -> np.ndarray:
    x1, y1 = max(0, int(bbox.x1)), max(0, int(bbox.y1))
    x2, y2 = min(img.shape[1], int(bbox.x2)), min(img.shape[0], int(bbox.y2))
    return img[y1:y2, x1:x2]


def match_bbox_ncc(src_img: np.ndarray, src_bbox: BBox,
                   dst_img: np.ndarray, F_src_to_dst: np.ndarray,
                   candidate_bboxes: List[BBox],
                   epipolar_tol_px: float = 30.0,
                   min_score: float = 0.30
                   ) -> Optional[Tuple[BBox, float, np.ndarray]]:
    """
    Find the candidate bbox in ``dst_img`` that best matches the cropped
    ``src_bbox`` content (NCC), constrained by the epipolar line.

    Returns (matched_bbox, ncc_score, sub_pixel_centre_xy) or None.
    """
    template = _safe_crop(src_img, src_bbox)
    if template.size == 0:
        return None

    line = epipolar_line(F_src_to_dst, src_bbox.center)

    best: Optional[Tuple[BBox, float, np.ndarray]] = None
    for cand in candidate_bboxes:
        if point_line_distance_px(cand.center, line) > epipolar_tol_px:
            continue

        tw = max(4, int(cand.w))
        th = max(4, int(cand.h))
        tpl = cv2.resize(template, (tw, th), interpolation=cv2.INTER_LINEAR)

        # Search ROI = candidate bbox + 25% padding (sub-pixel slack)
        pad = max(8, int(0.25 * max(cand.w, cand.h)))
        rx1 = max(0, int(cand.x1) - pad)
        ry1 = max(0, int(cand.y1) - pad)
        rx2 = min(dst_img.shape[1], int(cand.x2) + pad)
        ry2 = min(dst_img.shape[0], int(cand.y2) + pad)
        if rx2 - rx1 < tw + 2 or ry2 - ry1 < th + 2:
            continue
        roi = dst_img[ry1:ry2, rx1:rx2]

        result = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if max_val < min_score:
            continue

        match_x = rx1 + max_loc[0] + tw / 2.0
        match_y = ry1 + max_loc[1] + th / 2.0

        if best is None or max_val > best[1]:
            best = (cand, float(max_val), np.array([match_x, match_y]))

    return best


# ──────────────────────────────────────────────────────────────────────────────
#  Size estimator
# ──────────────────────────────────────────────────────────────────────────────


class SizeEstimator:
    """
    Frame-by-frame size estimation for a 3-camera triangular payload.

    Parameters
    ----------
    cameras : dict[str, CameraConfig]
        Must contain exactly three calibrated cameras.
    mode : {'stereo', 'trifocal'}
        'stereo'  — match the primary camera against one other.
        'trifocal'— match the primary camera against both others
                    and triangulate from all 3 views simultaneously.
    primary_camera : str, optional
        Name of the reference camera.  Defaults to the first key.
    stereo_pair : tuple[str, str], optional
        Only used in mode='stereo'.  Defaults to the pair with the
        longest baseline (best disparity SNR).
    epipolar_tolerance_px, min_ncc_score :
        Robustness knobs for bbox matching.
    """

    def __init__(self,
                 cameras: Dict[str, CameraConfig],
                 mode: str = 'trifocal',
                 primary_camera: Optional[str] = None,
                 stereo_pair: Optional[Tuple[str, str]] = None,
                 epipolar_tolerance_px: float = 30.0,
                 min_ncc_score: float = 0.30):
        if mode not in ('stereo', 'trifocal'):
            raise ValueError(f"mode must be 'stereo' or 'trifocal' (got {mode!r})")
        if len(cameras) != 3:
            raise ValueError(f'expected exactly 3 cameras, got {len(cameras)}')

        self.cameras = cameras
        self.mode = mode
        self.epi_tol = epipolar_tolerance_px
        self.min_ncc = min_ncc_score

        names = list(cameras.keys())
        self.primary = primary_camera if primary_camera is not None else names[0]
        if self.primary not in cameras:
            raise ValueError(f'primary camera {self.primary!r} not in {names}')

        if mode == 'stereo':
            if stereo_pair is None:
                pairs = list(itertools.combinations(names, 2))
                baselines = {p: np.linalg.norm(cameras[p[0]].center - cameras[p[1]].center)
                             for p in pairs}
                stereo_pair = max(baselines, key=baselines.get)
            if self.primary not in stereo_pair:
                raise ValueError(f'primary {self.primary!r} not in stereo_pair {stereo_pair}')
            self._partners = [c for c in stereo_pair if c != self.primary]
        else:
            self._partners = [c for c in names if c != self.primary]

        # Precompute fundamental matrices primary → each partner (caching helps real-time)
        self._F = {p: fundamental_matrix(cameras[self.primary], cameras[p])
                   for p in self._partners}

    # ── public API ────────────────────────────────────────────────────────────

    def estimate(self,
                 images: Dict[str, np.ndarray],
                 detections: Dict[str, List[Detection]],
                 ) -> List[SizeEstimate]:
        """
        Estimate the physical size of every detection in the primary camera.

        Detections in non-primary cameras are used as candidates for
        cross-camera matching.  Detections that cannot be matched to at
        least one partner camera are returned with ``num_views_used=1``
        and NaN size — the caller can decide whether to drop them.
        """
        for name in (self.primary, *self._partners):
            if name not in images:
                raise KeyError(f'image for camera {name!r} missing')

        primary_cam = self.cameras[self.primary]
        primary_img = images[self.primary]
        primary_dets = detections.get(self.primary, [])

        results: List[SizeEstimate] = []
        for det in primary_dets:
            obs: List[Tuple[CameraConfig, np.ndarray]] = [
                (primary_cam, det.bbox.center)
            ]
            scores: List[float] = []

            for partner in self._partners:
                partner_dets = detections.get(partner, [])
                # If class labels are available, prefer same-class candidates;
                # fall back to all if none match.
                same_class = [d for d in partner_dets
                              if det.class_name is None
                              or d.class_name is None
                              or d.class_name == det.class_name]
                cands = same_class if same_class else partner_dets
                cand_bboxes = [d.bbox for d in cands]

                match = match_bbox_ncc(
                    primary_img, det.bbox,
                    images[partner], self._F[partner],
                    cand_bboxes,
                    epipolar_tol_px=self.epi_tol,
                    min_score=self.min_ncc,
                )
                if match is not None:
                    _bb, score, sub_centre = match
                    obs.append((self.cameras[partner], sub_centre))
                    scores.append(score)

            results.append(self._finalize(det, obs, scores))

        return results

    # ── helpers ───────────────────────────────────────────────────────────────

    def _finalize(self, det: Detection,
                  obs: List[Tuple[CameraConfig, np.ndarray]],
                  scores: List[float]) -> SizeEstimate:
        primary_cam = self.cameras[self.primary]

        if len(obs) < 2:
            return SizeEstimate(
                primary_camera=self.primary, bbox=det.bbox,
                position_world=np.full(3, np.nan),
                range_m=float('nan'),
                width_m=float('nan'), height_m=float('nan'),
                diagonal_m=float('nan'),
                num_views_used=1, match_score=0.0,
                class_name=det.class_name,
            )

        if len(obs) == 2:
            # Use OpenCV's optimized 2-view triangulation
            cam_a, pt_a = obs[0]
            cam_b, pt_b = obs[1]
            X_h = cv2.triangulatePoints(
                cam_a.P, cam_b.P,
                pt_a.reshape(2, 1), pt_b.reshape(2, 1),
            )
            X_world = (X_h[:3] / X_h[3]).reshape(3)
        else:
            X_world = triangulate_dlt(obs)

        X_cam = primary_cam.R @ X_world + primary_cam.t
        Z = float(X_cam[2])

        if not np.isfinite(Z) or Z <= 0:
            width = height = diag = float('nan')
        else:
            width = det.bbox.w * Z / primary_cam.fx
            height = det.bbox.h * Z / primary_cam.fy
            diag = float(np.hypot(width, height))

        return SizeEstimate(
            primary_camera=self.primary, bbox=det.bbox,
            position_world=X_world,
            range_m=Z,
            width_m=width, height_m=height, diagonal_m=diag,
            num_views_used=len(obs),
            match_score=float(np.mean(scores)) if scores else 0.0,
            class_name=det.class_name,
        )


# ──────────────────────────────────────────────────────────────────────────────
#  Synthetic scene generator (self-test only)
# ──────────────────────────────────────────────────────────────────────────────


def make_triangle_cameras(image_size: Tuple[int, int] = (640, 480),
                          focal_length_px: float = 600.0,
                          baseline_m: float = 0.15
                          ) -> Dict[str, CameraConfig]:
    """3 cameras at vertices of an equilateral triangle in the XY plane,
    all looking along world +Z.  Triangle side length = ``baseline_m``."""
    W, H = image_size
    K = np.array([[focal_length_px, 0.0, W / 2.0],
                  [0.0, focal_length_px, H / 2.0],
                  [0.0, 0.0, 1.0]])

    r = baseline_m / np.sqrt(3)  # circumradius of equilateral triangle
    centres = {
        'cam0': np.array([0.0,            r,        0.0]),
        'cam1': np.array([-baseline_m/2, -r / 2,    0.0]),
        'cam2': np.array([ baseline_m/2, -r / 2,    0.0]),
    }
    # All cameras look forward (+Z world). OpenCV convention: +Y is "down" in
    # the image, so we flip world Y → cam Y while keeping X and Z aligned.
    R = np.array([[1.0,  0.0, 0.0],
                  [0.0, -1.0, 0.0],
                  [0.0,  0.0, 1.0]])

    out = {}
    for name, pos in centres.items():
        t = -R @ pos
        out[name] = CameraConfig(name=name, K=K, R=R, t=t, image_size=image_size)
    return out


@dataclass
class _SynthObject:
    name: str
    centre: np.ndarray
    width_m: float
    height_m: float
    texture_seed: int

    def corners_3d(self) -> np.ndarray:
        cx, cy, cz = self.centre
        hw, hh = self.width_m / 2.0, self.height_m / 2.0
        return np.array([
            [cx - hw, cy + hh, cz],
            [cx + hw, cy + hh, cz],
            [cx + hw, cy - hh, cz],
            [cx - hw, cy - hh, cz],
        ])


def _render_synth_scene(cams: Dict[str, CameraConfig],
                        objects: List[_SynthObject],
                        bg_noise_std: float = 12.0
                        ) -> Tuple[Dict[str, np.ndarray], Dict[str, List[Detection]]]:
    """Render each camera's view and emit per-camera ground-truth detections."""
    rng_bg = np.random.default_rng(0)
    images: Dict[str, np.ndarray] = {}
    detections: Dict[str, List[Detection]] = {n: [] for n in cams}

    for name, cam in cams.items():
        W, H = cam.image_size
        img = (rng_bg.normal(127.0, bg_noise_std, (H, W, 3))
               .clip(0, 255).astype(np.uint8))

        for obj in objects:
            corners_2d = cam.project(obj.corners_3d())
            x1, y1 = corners_2d.min(axis=0)
            x2, y2 = corners_2d.max(axis=0)
            xi1, yi1 = max(0, int(x1)), max(0, int(y1))
            xi2, yi2 = min(W, int(x2)), min(H, int(y2))
            if xi2 - xi1 < 6 or yi2 - yi1 < 6:
                continue
            # Object-specific reproducible texture so NCC has signal to match
            tex = np.random.default_rng(obj.texture_seed).uniform(0, 255, (96, 96, 3)).astype(np.uint8)
            img[yi1:yi2, xi1:xi2] = cv2.resize(tex, (xi2 - xi1, yi2 - yi1),
                                               interpolation=cv2.INTER_LINEAR)
            cv2.rectangle(img, (xi1, yi1), (xi2 - 1, yi2 - 1), (255, 255, 255), 1)
            detections[name].append(Detection(
                camera_name=name,
                bbox=BBox(xi1, yi1, xi2, yi2),
                class_name=obj.name,
                confidence=1.0,
            ))
        images[name] = img

    return images, detections


# ──────────────────────────────────────────────────────────────────────────────
#  Self-test
# ──────────────────────────────────────────────────────────────────────────────


def _self_test() -> None:
    print('Building synthetic 3-camera scene...')
    cams = make_triangle_cameras(image_size=(640, 480),
                                 focal_length_px=600.0,
                                 baseline_m=0.15)

    objects = [
        _SynthObject('krill_swarm',  np.array([ 0.00,  0.00, 2.0]), 0.05, 0.05, 1),
        _SynthObject('siphonophore', np.array([ 0.40,  0.20, 4.0]), 0.30, 0.50, 2),
        _SynthObject('larvacean',    np.array([-0.30, -0.10, 8.0]), 0.10, 0.10, 3),
    ]

    images, detections = _render_synth_scene(cams, objects)

    for mode in ('stereo', 'trifocal'):
        print(f"\n{'═' * 78}\n  mode = {mode}\n{'═' * 78}")
        est = SizeEstimator(cams, mode=mode, primary_camera='cam0')
        results = est.estimate(images, detections)

        hdr = (f"{'object':<14}{'GT W×H (cm)':>14}{'est W×H (cm)':>14}"
               f"{'GT depth (m)':>14}{'est depth (m)':>15}"
               f"{'NCC':>7}{'views':>7}")
        print(hdr)
        print('─' * len(hdr))
        for r in results:
            gt = next(o for o in objects if o.name == r.class_name)
            est_wh  = f"{r.width_m*100:.1f}×{r.height_m*100:.1f}" if np.isfinite(r.width_m)  else '   —'
            est_z   = f"{r.range_m:.2f}"                          if np.isfinite(r.range_m)  else '  —'
            print(f"{gt.name:<14}"
                  f"{gt.width_m*100:>6.1f}×{gt.height_m*100:<6.1f}"
                  f"{est_wh:>14}"
                  f"{gt.centre[2]:>14.2f}"
                  f"{est_z:>15}"
                  f"{r.match_score:>7.2f}"
                  f"{r.num_views_used:>7d}")

    # Save the synthetic camera views for visual sanity-check
    try:
        out_dir = '/tmp/size_estimator_test'
        os.makedirs(out_dir, exist_ok=True)
        for name, img in images.items():
            cv2.imwrite(os.path.join(out_dir, f'{name}.png'), img)
        print(f'\nSaved synthetic views → {out_dir}/')
    except Exception as e:
        print(f'\n(could not save images: {e})')


if __name__ == '__main__':
    _self_test()
