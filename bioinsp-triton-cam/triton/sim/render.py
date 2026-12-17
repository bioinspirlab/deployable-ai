"""
Per-camera renderer: scene -> linear RGB radiance -> RGGB Bayer mosaic (uint8).

Objects are modelled in 3D and projected through the rig camera model, so size, perspective,
distortion and stereo disparity are all consistent with the calibration. Each object is drawn
into a small premultiplied-RGBA patch, defocus-blurred by its depth, and composited far to near.

Bayer layout matches GenICam BayerRG8 (R at pixel (0, 0)): rows R G R G ... / G B G B ...
Note OpenCV names this pattern differently: cv2.COLOR_BayerRG2RGB on this mosaic returns BGR.
"""

import math
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional, Tuple

import cv2
import numpy as np

from .rig import RigCamera
from .scene import Population, Scene
from .sprites import SpriteBank

SHIFT = 3                    # cv2 fixed-point sub-pixel bits for drawing
SCALE = 1 << SHIFT
NOISE_PAD = 64               # noise bank margin = range of per-frame random offsets
SENSOR_BANDS = 4

_pool: Optional[ThreadPoolExecutor] = None


_sprite_banks: Dict[str, SpriteBank] = {}


def sprite_bank(path: Optional[str]) -> Optional[SpriteBank]:
    """Load (once per process) the sprite bank at path; None/empty path = procedural krill."""
    if not path:
        return None
    if path not in _sprite_banks:
        _sprite_banks[path] = SpriteBank(path)
    return _sprite_banks[path]


def _sensor_pool() -> ThreadPoolExecutor:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=SENSOR_BANDS, thread_name_prefix='sim-sensor')
    return _pool


def _fp(p: np.ndarray) -> np.ndarray:
    return np.round(p * SCALE).astype(np.int32)


# --- krill body model (body frame: +x head, +y ventral, +z lateral; units of body length) ---

_SPINE_S = np.linspace(-0.5, 0.5, 13)
# Half-width profile along the spine (fraction of length): narrow tail, widest carapace.
_HALF_WIDTH = np.interp(_SPINE_S, [-0.5, -0.4, -0.1, 0.15, 0.35, 0.5],
                        [0.012, 0.03, 0.055, 0.075, 0.07, 0.03])


def _krill_geometry(length: float, bend: float):
    """Krill parts in the body frame (metres)."""
    s = _SPINE_S
    spine = np.stack([s, bend * (s ** 2 - 0.25), np.zeros_like(s)], 1) * length
    half_w = _HALF_WIDTH * length
    head = spine[-2]
    eye_r = 0.035 * length
    eyes = np.array([[0.42, -0.01, 0.06], [0.42, -0.01, -0.06]]) * length
    antennae = []
    for side in (-1, 1):
        a = np.linspace(0, 1, 6)[:, None]
        antennae.append(head + np.concatenate([0.45 * a, -0.08 * a ** 2, side * (0.03 + 0.08 * a)], 1) * length)
    legs = []
    for x in np.linspace(-0.25, 0.2, 7):
        base = np.array([x, 0.04, 0.0]) * length
        legs.append(np.array([base, base + np.array([0.02, 0.09, 0.0]) * length]))
    tail = spine[0]
    fan = np.array([tail, tail + np.array([-0.09, 0.0, 0.07]) * length,
                    tail + np.array([-0.11, 0.0, 0.0]) * length,
                    tail + np.array([-0.09, 0.0, -0.07]) * length])
    gut = (8, 11)   # spine index range of the pigmented thorax spot (behind the head)
    return spine, half_w, eyes, eye_r, antennae, legs, fan, gut


class Renderer:
    def __init__(self, cam: RigCamera, cfg: Dict[str, Any], rng: np.random.Generator):
        self.cam = cam
        self.rng = rng
        self.optics = cfg.get('optics', {})
        self.lighting = cfg.get('lighting', {})
        self.water = cfg.get('water', {})
        self.sensor = cfg.get('sensor', {})
        self.krill_cfg = cfg.get('krill', {})
        self.particle_cfg = cfg.get('particles', {})
        self.H, self.W = cam.height, cam.width
        self.focus = float(self.optics.get('focus_distance_m', 0.3))
        self.aperture = float(self.optics.get('aperture_mm', 2.0)) / 1000.0
        self.exposure = float(self.lighting.get('exposure', 0.9))
        self.ref_range = float(self.lighting.get('reference_range_m', 0.3))
        self.beam_power = float(self.lighting.get('beam_power', 2.0))
        self.attenuation = float(self.water.get('attenuation_per_m', 0.15))
        self.max_gain = float(self.lighting.get('max_gain', 1.6))
        # Real-krill sprites (krill.sprites) replace the procedural body when configured.
        self.sprites = sprite_bank(self.krill_cfg.get('sprites_path'))
        self.bokeh_cfg = cfg.get('bokeh', {})
        self.background, self.vignette = self._static_layers()
        self.noise_bank = rng.standard_normal((self.H + NOISE_PAD, self.W + NOISE_PAD), dtype=np.float32)

    def _static_layers(self) -> Tuple[np.ndarray, np.ndarray]:
        H, W = self.H, self.W
        y, x = np.mgrid[0:H, 0:W].astype(np.float32)
        xn = (x - self.cam.cx) / self.cam.fx
        yn = (y - self.cam.cy) / self.cam.fy
        r2 = xn ** 2 + yn ** 2
        vig_k = float(self.optics.get('vignetting', 0.35))
        vignette = (1.0 / (1.0 + vig_k * r2)) ** 2
        # Backscatter from the rig lights. water.radial_profile is the background as measured in
        # real frames (relative to the centre, vignetting included), vs normalized radius, so
        # divide the vignetting back out: the sensor stage applies it to the whole frame.
        color = np.asarray(self.water.get('center_color', [0.100, 0.154, 0.225]), dtype=np.float32)
        prof = np.asarray(self.water.get('radial_profile', [[0.0, 1.0], [1.5, 0.1]]), dtype=np.float32)
        shape = np.interp(np.sqrt(r2), prof[:, 0], prof[:, 1]).astype(np.float32) / vignette
        bg = shape[..., None] * color[None, None, :]
        return bg.astype(np.float32), vignette.astype(np.float32)

    # --- shared helpers ---

    def _illumination(self, X_cam: np.ndarray) -> np.ndarray:
        r = np.linalg.norm(X_cam, axis=-1)
        cos_t = np.clip(X_cam[..., 2] / np.maximum(r, 1e-9), 0, 1)
        light = (self.exposure * (self.ref_range / r) ** 2 * np.exp(-2 * self.attenuation * r)
                 * cos_t ** self.beam_power)
        # The lights sit beside the cameras, so objects right at the port are not lit 1/r^2-hard.
        return np.minimum(light, self.exposure * self.max_gain)

    def _defocus_sigma(self, z: float) -> float:
        """Gaussian sigma (px) of the thin-lens blur circle at depth z."""
        c = self.cam.fx * self.aperture * abs(1.0 / z - 1.0 / self.focus)
        return 0.5 * c

    def _composite(self, canvas: np.ndarray, rgb: np.ndarray, a: np.ndarray, x0: int, y0: int):
        """Premultiplied 'over' of a patch at (x0, y0), clipped to the canvas."""
        h, w = a.shape
        X0, Y0 = max(x0, 0), max(y0, 0)
        X1, Y1 = min(x0 + w, self.W), min(y0 + h, self.H)
        if X1 <= X0 or Y1 <= Y0:
            return
        sx, sy = X0 - x0, Y0 - y0
        a_ = a[sy:sy + Y1 - Y0, sx:sx + X1 - X0, None]
        dst = canvas[Y0:Y1, X0:X1]
        dst *= (1.0 - a_)
        dst += rgb[sy:sy + Y1 - Y0, sx:sx + X1 - X0]

    # --- krill ---

    def _draw_krill(self, canvas, pop: Population, i: int):
        if self.sprites is not None:
            return self._draw_krill_sprite(canvas, pop, i)
        cam = self.cam
        traits = pop.traits[i]
        length = pop.size[i]
        spine, half_w, eyes, eye_r, antennae, legs, fan, gut = _krill_geometry(length, -0.15 + 0.4 * traits[0])
        R, p = pop.rot[i], pop.pos[i]
        parts = [spine, eyes, fan] + antennae + legs
        counts = [len(x) for x in parts]
        X = np.concatenate(parts) @ R.T + p
        uv, z, valid = cam.project(X)
        if not valid.all():
            return
        X_cam = cam.to_camera(p[None])[0]
        zc = X_cam[2]
        sigma = self._defocus_sigma(zc)
        pad = int(math.ceil(3 * sigma + 0.08 * cam.fx * length / zc)) + 3
        x0, y0 = np.floor(uv.min(0)).astype(int) - pad
        x1, y1 = np.ceil(uv.max(0)).astype(int) + pad
        if x1 < 0 or y1 < 0 or x0 >= self.W or y0 >= self.H:
            return
        w, h = x1 - x0, y1 - y0
        if w * h > self.W * self.H // 2:
            return
        uv = uv - np.array([x0, y0])
        splits = np.cumsum(counts)[:-1]
        uv_parts = np.split(uv, splits)
        z_parts = np.split(z, splits)
        uv_spine, uv_eyes, uv_fan = uv_parts[0], uv_parts[1], uv_parts[2]
        r_spine = cam.fx * half_w / z_parts[0]
        r_eye = cam.fx * eye_r / z_parts[1]

        body = np.zeros((h, w), np.uint8)
        spot_m = np.zeros((h, w), np.uint8)
        eye_m = np.zeros((h, w), np.uint8)
        thin = np.zeros((h, w), np.uint8)
        self._tube(body, uv_spine, r_spine)
        self._tube(spot_m, uv_spine[gut[0]:gut[1]], 0.45 * r_spine[gut[0]:gut[1]])
        cv2.fillConvexPoly(body, _fp(cv2.convexHull(uv_fan.astype(np.float32)).reshape(-1, 2)),
                           255, cv2.LINE_AA, SHIFT)
        for c, r in zip(_fp(uv_eyes), np.maximum(1, (r_eye * SCALE).astype(int))):
            cv2.circle(eye_m, (int(c[0]), int(c[1])), int(r), 255, -1, cv2.LINE_AA, SHIFT)
        line_px = max(1, int(round(cam.fx * 0.004 * length / zc)))
        cv2.polylines(thin, [_fp(poly) for poly in uv_parts[3:]], False, 255, line_px, cv2.LINE_AA, SHIFT)
        # Translucent bodies scatter most light at their outline: a brighter rim over a dim core.
        rim_px = max(1, int(round(0.3 * float(np.median(r_spine)))))
        rim = cv2.subtract(body, cv2.erode(body, np.ones((2 * rim_px + 1,) * 2, np.uint8)))

        # Layers composited bottom to top (appendages, body, rim, thorax spot, eyes). With
        # per-layer coverage m_k, layer k shows through with weight m_k * prod_{j above k} (1 - m_j).
        kc = self.krill_cfg
        light = float(self._illumination(X_cam)) * pop.alpha[i]
        body_c = np.asarray(kc.get('body_color', [0.62, 0.68, 0.95]), np.float32) * (0.85 + 0.3 * traits[1:4])
        spot_c = np.asarray(kc.get('thorax_color', [0.95, 0.45, 0.40]), np.float32)
        colors = np.stack([body_c, body_c, body_c * 1.15, spot_c]).astype(np.float32) * light  # eyes black
        opacities = (float(kc.get('appendage_opacity', 0.5)), float(kc.get('body_opacity', 0.45)),
                     float(kc.get('rim_opacity', 0.85)), float(kc.get('thorax_opacity', 0.35)), 0.8)
        weights = np.empty((h, w, 4), np.float32)
        transmit = 1.0 - eye_m.astype(np.float32) * (opacities[4] / 255.0)
        for k, mask in ((3, spot_m), (2, rim), (1, body), (0, thin)):
            m = mask.astype(np.float32) * (opacities[k] / 255.0)
            weights[..., k] = m * transmit
            transmit *= 1.0 - m
        rgb = weights @ colors
        a = (1.0 - transmit) * pop.alpha[i]   # fade in/out (rgb carries it via `light`; premultiplied)
        if sigma > 0.4:
            rgb = cv2.GaussianBlur(rgb, (0, 0), sigma)
            a = cv2.GaussianBlur(a, (0, 0), sigma)
        self._composite(canvas, rgb, a, x0, y0)

    def _draw_krill_sprite(self, canvas, pop: Population, i: int):
        """Add a real krill sprite, scaled/rotated to the projected body axis, lit by range."""
        cam = self.cam
        R, p, length = pop.rot[i], pop.pos[i], pop.size[i]
        ends = p + np.array([[0.5, 0.0, 0.0], [-0.5, 0.0, 0.0]]) * length @ R.T   # head, tail
        uv, _, valid = cam.project(np.vstack([p, ends]))
        if not valid.all():
            return
        d = uv[1] - uv[2]
        length_px = float(np.hypot(*d))
        if length_px < 3:
            return
        traits = pop.traits[i]
        idx = self.sprites.choose(length_px, traits[4])
        warped = self.sprites.warp(idx, length_px, math.degrees(math.atan2(d[1], d[0])),
                                   traits[5] < 0.5, (uv[0, 0], uv[0, 1]))
        if warped is None:
            return
        patch, x0, y0 = warped
        X_cam = cam.to_camera(p[None])[0]
        sigma = self._defocus_sigma(X_cam[2])
        if sigma > 1.0:   # sprites already carry a little blur of their own
            patch = cv2.GaussianBlur(patch, (0, 0), sigma)
        # Sprites were cut at roughly the reference range, so scale by light relative to it.
        gain = float(self._illumination(X_cam)) / self.exposure * pop.alpha[i]
        h, w = patch.shape[:2]
        X0, Y0, X1, Y1 = max(x0, 0), max(y0, 0), min(x0 + w, self.W), min(y0 + h, self.H)
        if X1 > X0 and Y1 > Y0:
            # Translucent krill mostly add light (scatter) over the background.
            canvas[Y0:Y1, X0:X1] += gain * patch[Y0 - y0:Y1 - y0, X0 - x0:X1 - x0]

    @staticmethod
    def _tube(mask: np.ndarray, pts: np.ndarray, radii: np.ndarray):
        """Tapered capsule through 2-D points with per-point radii."""
        d = np.diff(pts, axis=0)
        n = np.stack([-d[:, 1], d[:, 0]], 1) / np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-9)
        a, b = pts[:-1], pts[1:]
        ra, rb = radii[:-1, None], radii[1:, None]
        quads = _fp(np.stack([a + n * ra, b + n * rb, b - n * rb, a - n * ra], 1))
        centers = _fp(pts)
        rads = np.maximum(1, (radii * SCALE).astype(int))
        for k in range(len(pts)):
            cv2.circle(mask, (int(centers[k, 0]), int(centers[k, 1])), int(rads[k]), 255, -1, cv2.LINE_AA, SHIFT)
            if k < len(quads):
                cv2.fillConvexPoly(mask, quads[k], 255, cv2.LINE_AA, SHIFT)

    # --- particles ---

    def _draw_particles(self, canvas, pop: Population, idx: np.ndarray, uv: np.ndarray, X_cam: np.ndarray):
        if len(idx) == 0:
            return
        cam = self.cam
        color = np.asarray(self.particle_cfg.get('color', [0.75, 0.78, 0.80]), np.float32)
        opacity = float(self.particle_cfg.get('opacity', 0.8))
        light = self._illumination(X_cam)
        for j, i in enumerate(idx):
            z = X_cam[j, 2]
            traits = pop.traits[i]
            r_px = 0.5 * cam.fx * pop.size[i] / z
            aspect = 1.0 + 1.5 * traits[0]
            sig_obj = max(r_px / 1.5, 0.35)
            sd = self._defocus_sigma(z)
            s_major = math.sqrt((sig_obj * aspect) ** 2 + sd ** 2 + 0.25)
            s_minor = math.sqrt(sig_obj ** 2 + sd ** 2 + 0.25)
            # Peak coverage falls as defocus spreads the same projected area.
            peak = min(1.0, opacity * (sig_obj ** 2 * aspect) / (s_major * s_minor) * 1.6)
            if peak * light[j] < 0.003:
                continue
            ext = int(math.ceil(3 * s_major))
            cx, cy = uv[j]
            x0, y0 = int(math.floor(cx)) - ext, int(math.floor(cy)) - ext
            yy, xx = np.ogrid[0:2 * ext + 2, 0:2 * ext + 2]
            dx, dy = (xx + (x0 - cx)).astype(np.float32), (yy + (y0 - cy)).astype(np.float32)
            th = math.pi * traits[1]
            c, s = math.cos(th), math.sin(th)
            u = (c * dx + s * dy) / s_major
            v = (-s * dx + c * dy) / s_minor
            a = peak * np.exp(-0.5 * (u * u + v * v))
            rgb = a[..., None] * (color * (light[j] * (0.7 + 0.5 * traits[2])))
            self._composite(canvas, rgb, a, x0, y0)

    def _draw_bokeh(self, canvas, pop: Population):
        """Near particles far out of focus: flat, soft-edged discs of the blur-circle size."""
        if not len(pop):
            return
        cam, bc = self.cam, self.bokeh_cfg
        uv, z, valid = cam.project(pop.pos)
        X_cam = cam.to_camera(pop.pos)
        light = self._illumination(X_cam)
        color = np.asarray(bc.get('color', [0.80, 0.70, 0.38]), np.float32)
        opacity = float(bc.get('opacity', 0.3))
        for i in np.flatnonzero(valid):
            # blur-circle diameter c = 2 * sigma (see _defocus_sigma), so its radius is sigma
            radius = max(self._defocus_sigma(z[i]), 0.5 * cam.fx * pop.size[i] / z[i])
            cx, cy = uv[i]
            ext = int(math.ceil(radius)) + 2
            if cx < -ext or cy < -ext or cx > self.W + ext or cy > self.H + ext:
                continue
            x0, y0 = int(math.floor(cx)) - ext, int(math.floor(cy)) - ext
            yy, xx = np.ogrid[0:2 * ext + 2, 0:2 * ext + 2]
            dist = np.sqrt(((xx + (x0 - cx)) ** 2 + (yy + (y0 - cy)) ** 2).astype(np.float32))
            level = opacity * (0.4 + 0.6 * pop.traits[i, 0])
            a = np.clip(radius - dist + 0.5, 0.0, 1.0) * level
            rgb = a[..., None] * (color * light[i])
            self._composite(canvas, rgb, a, x0, y0)

    # --- frame ---

    def render_rgb(self, scene: Scene) -> np.ndarray:
        """Linear RGB radiance (H x W x 3 float32, ~0..1)."""
        cam = self.cam
        canvas = self.background.copy()
        items = []   # (depth, kind, index)
        k = scene.krill
        if len(k):
            uv, z, valid = cam.project(k.pos)
            for i in np.flatnonzero(valid):
                items.append((z[i], 'k', i))
        p = scene.particles
        if len(p):
            uv_p, z_p, valid_p = cam.project(p.pos)
            margin = 20
            with np.errstate(invalid='ignore'):
                on = valid_p & (uv_p[:, 0] > -margin) & (uv_p[:, 0] < self.W + margin) \
                    & (uv_p[:, 1] > -margin) & (uv_p[:, 1] < self.H + margin)
            for i in np.flatnonzero(on):
                items.append((z_p[i], 'p', i))
        X_cam_p = cam.to_camera(p.pos) if len(p) else None
        items.sort(key=lambda it: -it[0])   # far to near
        # Batch consecutive particles (they don't need per-object geometry) to cut call overhead.
        batch = []
        for _, kind, i in items:
            if kind == 'p':
                batch.append(i)
                continue
            if batch:
                b = np.array(batch)
                self._draw_particles(canvas, p, b, uv_p[b], X_cam_p[b])
                batch = []
            self._draw_krill(canvas, k, i)
        if batch:
            b = np.array(batch)
            self._draw_particles(canvas, p, b, uv_p[b], X_cam_p[b])
        self._draw_bokeh(canvas, scene.bokeh)
        return canvas

    def to_bayer(self, rgb: np.ndarray) -> np.ndarray:
        """Mosaic linear RGB to an RGGB uint8 frame with vignetting, shot/read noise and gamma."""
        H, W = self.H, self.W
        out = np.empty((H, W), np.uint8)
        # Noise comes from a fixed bank read at a random offset each frame: far cheaper than
        # drawing 3 M normals per frame, and the shifted pattern is not temporally correlated.
        oy, ox = self.rng.integers(0, NOISE_PAD, 2)
        noise = self.noise_bank[oy:oy + H, ox:ox + W]
        rows = H // SENSOR_BANDS // 2 * 2    # even band height keeps the RGGB phase per band
        bands = [(y, H if b == SENSOR_BANDS - 1 else y + rows)
                 for b, y in enumerate(range(0, rows * SENSOR_BANDS, rows))]
        # cv2 releases the GIL, and cv2.pow is single-threaded, so bands run in parallel.
        list(_sensor_pool().map(lambda band: self._sensor_band(rgb, noise, out, *band), bands))
        return out

    def _sensor_band(self, rgb, noise, out, y0, y1):
        s = self.sensor
        m = np.empty((y1 - y0, self.W), np.float32)
        src = rgb[y0:y1]
        m[0::2, 0::2] = src[0::2, 0::2, 0]   # R
        m[0::2, 1::2] = src[0::2, 1::2, 1]   # G
        m[1::2, 0::2] = src[1::2, 0::2, 1]   # G
        m[1::2, 1::2] = src[1::2, 1::2, 2]   # B
        cv2.multiply(m, self.vignette[y0:y1], dst=m)
        cv2.max(m, 0.0, dst=m)
        read = float(s.get('read_noise_dn', 1.5)) / 255.0
        shot = float(s.get('shot_noise', 0.004))
        if read > 0 or shot > 0:
            sd = cv2.multiply(m, shot)
            cv2.add(sd, read * read, dst=sd)
            cv2.sqrt(sd, dst=sd)
            cv2.multiply(sd, noise[y0:y1], dst=sd)
            cv2.add(m, sd, dst=m)
            cv2.max(m, 0.0, dst=m)
        cv2.min(m, 1.0, dst=m)
        gamma = float(s.get('gamma', 0.8))
        if gamma != 1.0:
            cv2.pow(m, gamma, dst=m)
        # convertScaleAbs saturates to uint8 (values are non-negative, so abs is a no-op)
        out[y0:y1] = cv2.convertScaleAbs(m, alpha=255.0, beta=float(s.get('black_level_dn', 2.0)))

    def render(self, scene: Scene) -> np.ndarray:
        return self.to_bayer(self.render_rgb(scene))
