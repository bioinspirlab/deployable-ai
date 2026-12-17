"""
Simulated stereo camera rig producing BayerRG8 frames of a midwater krill/particle scene.

    sim = SimulatedCameraRig.from_config('sim/sim_config.yaml')
    frames, truth = sim.step()          # frames: {display_name: SimulatedFrame}
    raw = frames['SimLeft'].as_numpy_ndarray()   # (1440, 2160, 1) uint8, RGGB

SimulatedFrame mirrors the parts of vmbpy.Frame the pipeline uses (pixel format, size,
as_numpy_ndarray, status, id, timestamp), so frames can go straight into FrameProcessor.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import yaml

from .render import Renderer
from .rig import Rig, RigCamera, load_rig
from .scene import Scene

try:
    # The driver compares against vmbpy enums, so use them when vmbpy is installed.
    from vmbpy import FrameStatus, PixelFormat
    _PIXEL_FORMAT, _COMPLETE = PixelFormat.BayerRG8, FrameStatus.Complete
except ImportError:
    _PIXEL_FORMAT, _COMPLETE = 'BayerRG8', 'Complete'

SIM_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(SIM_DIR, 'sim_config.yaml')


class SimulatedFrame:
    """Minimal stand-in for vmbpy.Frame holding one raw BayerRG8 image."""

    PIXEL_FORMAT = _PIXEL_FORMAT

    def __init__(self, data: np.ndarray, frame_id: int, timestamp_ns: int):
        self._data = data
        self._id = frame_id
        self._timestamp = timestamp_ns

    def get_pixel_format(self):
        return self.PIXEL_FORMAT

    def get_width(self) -> int:
        return self._data.shape[1]

    def get_height(self) -> int:
        return self._data.shape[0]

    def as_numpy_ndarray(self) -> np.ndarray:
        return self._data[..., None]          # vmbpy returns (H, W, 1) for Bayer formats

    def get_status(self):
        return _COMPLETE

    def get_id(self) -> int:
        return self._id

    def get_timestamp(self) -> int:
        return self._timestamp


@dataclass
class SimCamera:
    display_name: str
    channel: str
    rig_camera: RigCamera
    renderer: Renderer


def load_config(path: str) -> Dict[str, Any]:
    with open(path, 'r') as f:
        cfg = yaml.safe_load(f) or {}
    rig_path = cfg.get('rig_file', '../calibration/rig_used.json')
    if not os.path.isabs(rig_path):
        rig_path = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(path)), rig_path))
    cfg['rig_file'] = rig_path
    sprites = (cfg.get('krill') or {}).get('sprites')
    if sprites:
        if not os.path.isabs(sprites):
            sprites = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(path)), sprites))
        cfg['krill']['sprites_path'] = sprites
    return cfg


class SimulatedCameraRig:
    def __init__(self, cfg: Dict[str, Any], seed: Optional[int] = None):
        self.cfg = cfg
        seed = cfg.get('seed') if seed is None else seed
        self.rng = np.random.default_rng(seed)
        self.rig: Rig = load_rig(cfg['rig_file'])
        self.frame_rate = float(cfg.get('frame_rate', 10.0))
        self.scene = Scene(self.rig, cfg, seed=int(self.rng.integers(0, 2 ** 31)))
        self.cameras: List[SimCamera] = []
        for cc in cfg.get('cameras', [{'name': 'SimLeft', 'rig_camera': '1', 'channel': 'UMANTA_SIM001'}]):
            key = str(cc['rig_camera'])
            if key not in self.rig.cameras:
                raise ValueError(f"rig_camera {key!r} not in {cfg['rig_file']} "
                                 f"(available: {sorted(self.rig.cameras)})")
            rc = self.rig.cameras[key]
            renderer = Renderer(rc, cfg, np.random.default_rng(int(self.rng.integers(0, 2 ** 31))))
            self.cameras.append(SimCamera(cc['name'], cc['channel'], rc, renderer))
        self.frame_id = 0
        self._pool = ThreadPoolExecutor(max_workers=len(self.cameras), thread_name_prefix='sim-cam')

    @classmethod
    def from_config(cls, path: str = DEFAULT_CONFIG, seed: Optional[int] = None) -> 'SimulatedCameraRig':
        return cls(load_config(path), seed=seed)

    def step(self, timestamp: Optional[float] = None,
             include_objects: bool = False) -> Tuple[Dict[str, SimulatedFrame], Dict[str, Any]]:
        """
        Render the current scene for every camera (synchronised, as with the hardware trigger),
        then advance the scene by one frame period. Returns (frames, ground truth).
        """
        ts = time.time() if timestamp is None else timestamp
        self.frame_id += 1
        truth = self.scene.truth(self.rig, include_objects=include_objects)
        truth['frame_id'] = self.frame_id
        truth['utime'] = int(ts * 1e6)
        # Cameras render concurrently (the scene is read-only here); cv2/numpy release the GIL.
        images = list(self._pool.map(lambda cam: cam.renderer.render(self.scene), self.cameras))
        frames = {cam.display_name: SimulatedFrame(img, self.frame_id, int(ts * 1e9))
                  for cam, img in zip(self.cameras, images)}
        for key in ('krill_visible', 'krill_visible_large'):
            truth[key] = {cam.display_name: truth[key][cam.rig_camera.name] for cam in self.cameras}
        self.scene.step(1.0 / self.frame_rate)
        return frames, truth

    def summary(self) -> str:
        v = self.scene.volume
        k = self.cfg.get('krill', {})
        lines = [
            f"rig: {self.cfg['rig_file']} (baseline {self.rig.baseline * 1000:.1f} mm)",
            f"frame: {self.rig.image_size[0]}x{self.rig.image_size[1]} BayerRG8 @ {self.frame_rate:g} Hz",
            f"volume: z {v.z_range[0]:.3f}-{v.z_range[1]:.3f} m, {v.volume * 1000:.1f} L",
            f"krill: {k.get('density_per_m3')} /m^3 mean, length {k.get('length_mean_mm')} mm mean, "
            f"schedule {self.scene.schedule.type}",
            f"particles: {len(self.scene.particles)} in volume",
        ]
        for cam in self.cameras:
            lines.append(f"camera {cam.display_name}: rig cam {cam.rig_camera.name} -> {cam.channel}")
        return '\n'.join(lines)
