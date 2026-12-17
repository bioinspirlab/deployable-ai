"""Simulated midwater stereo camera rig (krill + marine snow) producing BayerRG8 frames."""

from .rig import Rig, RigCamera, load_rig
from .scene import DensitySchedule, Scene, ViewVolume
from .simulator import SimulatedCameraRig, SimulatedFrame, load_config

__all__ = ['Rig', 'RigCamera', 'load_rig', 'DensitySchedule', 'Scene', 'ViewVolume',
           'SimulatedCameraRig', 'SimulatedFrame', 'load_config']
