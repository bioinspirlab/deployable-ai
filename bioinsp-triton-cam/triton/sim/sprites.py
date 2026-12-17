"""
Krill sprites cut from real frames, so simulated krill look like the real thing to a detector.

Extraction (classical CV, no detector involved, to keep tests of the detector non-circular):
estimate the backscatter background, subtract it in linear light, threshold, and keep
connected components that are elongated, bluish (not yellow bokeh) and big enough. Each
sprite stores its background-free linear RGB light, major-axis length and angle.

    python3 -m sim sprites FRAME.png [FRAME2.png ...] --out sim/sprites/krill_sprites.npz

Rendering adds a sprite's light onto the frame (translucent krill mostly add light), scaled
so its major axis matches the krill's projected length and rotated to its projected heading.
"""

import math
from typing import List, Optional, Tuple

import cv2
import numpy as np

GAMMA = 0.8   # camera gamma used to linearize 8-bit frames


def _linear(bgr8: np.ndarray) -> np.ndarray:
    return (bgr8.astype(np.float32) / 255.0) ** (1.0 / GAMMA)


def _background(lin: np.ndarray) -> np.ndarray:
    """Smooth background: median of a downsampled frame, upsampled back."""
    h, w = lin.shape[:2]
    small = cv2.resize(lin, (w // 8, h // 8), interpolation=cv2.INTER_AREA)
    small8 = np.clip(small * 255 * 4, 0, 255).astype(np.uint8)          # median needs 8-bit
    med = cv2.medianBlur(small8, 15).astype(np.float32) / (255 * 4)
    return cv2.resize(med, (w, h), interpolation=cv2.INTER_LINEAR)


def extract(paths: List[str], min_length_px: float = 40.0, min_elongation: float = 2.5,
            threshold: float = 0.03, margin: int = 6) -> dict:
    sprites, lengths, angles, sources = [], [], [], []
    for path in paths:
        bgr = cv2.imread(path, cv2.IMREAD_COLOR)
        if bgr is None:
            raise FileNotFoundError(path)
        lin = _linear(bgr)
        fg = np.clip(lin - _background(lin), 0, None)
        lum = fg.mean(axis=2)
        mask = (lum > threshold).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        H, W = mask.shape
        for k in range(1, n):
            x, y, w, h, area = stats[k]
            if area < 120 or x <= margin or y <= margin or x + w >= W - margin or y + h >= H - margin:
                continue
            ys, xs = np.nonzero(labels[y:y + h, x:x + w] == k)
            pts = np.stack([xs, ys], 1).astype(np.float64)
            cov = np.cov((pts - pts.mean(0)).T)
            evals, evecs = np.linalg.eigh(cov)
            if evals[0] <= 0 or math.sqrt(evals[1] / evals[0]) < min_elongation:
                continue
            axis = evecs[:, 1]
            proj = (pts - pts.mean(0)) @ axis
            length = float(proj.max() - proj.min())
            if length < min_length_px:
                continue
            x0, y0, x1, y1 = x - margin, y - margin, x + w + margin, y + h + margin
            comp = (labels[y0:y1, x0:x1] == k).astype(np.uint8)
            soft = cv2.GaussianBlur(cv2.dilate(comp, np.ones((7, 7), np.uint8)).astype(np.float32), (0, 0), 2)
            crop = fg[y0:y1, x0:x1] * soft[..., None]
            b, g, r = crop.reshape(-1, 3).sum(0)
            if b < r:                    # yellowish blobs are out-of-focus particles, not krill
                continue
            sprites.append(crop[..., ::-1].astype(np.float16))     # store RGB (renderer order)
            lengths.append(length)
            angles.append(math.degrees(math.atan2(axis[1], axis[0])))
            sources.append(path)
    if not sprites:
        raise ValueError("no krill-like components found")
    out = {'lengths': np.array(lengths), 'angles': np.array(angles), 'sources': np.array(sources)}
    for i, s in enumerate(sprites):
        out[f'sprite_{i}'] = s
    return out


class SpriteBank:
    def __init__(self, path: str):
        data = np.load(path, allow_pickle=False)
        self.lengths = data['lengths'].astype(np.float64)
        self.angles = data['angles'].astype(np.float64)
        self.sprites = [data[f'sprite_{i}'].astype(np.float32) for i in range(len(self.lengths))]
        order = np.argsort(self.lengths)
        self._by_length = order

    def __len__(self):
        return len(self.sprites)

    def choose(self, target_px: float, u: float) -> int:
        """Pick a sprite (u in [0,1) from the krill's traits), preferring ones at least ~0.6x the
        target length so sprites are mostly shrunk rather than blown up."""
        ok = self._by_length[self.lengths[self._by_length] >= 0.6 * target_px]
        pool = ok if len(ok) else self._by_length[-max(1, len(self) // 5):]
        return int(pool[int(u * len(pool)) % len(pool)])

    def warp(self, idx: int, length_px: float, angle_deg: float, flip: bool,
             center: Tuple[float, float]) -> Optional[Tuple[np.ndarray, int, int]]:
        """Sprite scaled/rotated so its major axis is length_px at angle_deg, centred on `center`.
        Returns (linear RGB patch, x0, y0) or None if it would be degenerate."""
        spr = self.sprites[idx]
        if flip:
            spr = spr[:, ::-1]
            src_angle = 180.0 - self.angles[idx]
        else:
            src_angle = self.angles[idx]
        scale = length_px / self.lengths[idx]
        if scale * max(spr.shape[:2]) < 2:
            return None
        h, w = spr.shape[:2]
        # Rotate by (src - target) in image coordinates (y down) about the sprite centre.
        M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), src_angle - angle_deg, scale)
        diag = int(math.ceil(scale * math.hypot(w, h))) + 2
        M[0, 2] += diag / 2.0 - w / 2.0
        M[1, 2] += diag / 2.0 - h / 2.0
        # Interpolation keeps per-pixel (surface) brightness, which does not change with range;
        # range-dependent lighting is applied by the renderer.
        patch = cv2.warpAffine(spr, M, (diag, diag), flags=cv2.INTER_LINEAR, borderValue=0)
        return patch, int(round(center[0] - diag / 2.0)), int(round(center[1] - diag / 2.0))
