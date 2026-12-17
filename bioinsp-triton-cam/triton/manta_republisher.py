#!/usr/bin/env python3
"""
Camera Stream Republisher
Remaps and processes camera streams to MANTA_LEFT, MANTA_RIGHT, MANTA_CENTER
"""

import os
import sys
import lcm
import cv2
import yaml
import numpy as np
from threading import Lock
from collections import defaultdict
import threading

# Add mwt-lcm-types to Python path
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
mwt_path = os.path.join(parent_dir, 'mwt-lcm-types')
if os.path.exists(mwt_path):
    sys.path.insert(0, mwt_path)
else:
    # Fallback for different execution contexts
    alt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mwt-lcm-types')
    if os.path.exists(alt_path):
        sys.path.insert(0, alt_path)

try:
    from mwt import image_t
except ImportError:
    print("Error: Could not import image_t from mwt-lcm-types")
    print("Make sure mwt-lcm-types is in the correct location")
    sys.exit(1)


# image_t Bayer formats name the true sensor layout (RGGB = R at pixel 0,0). OpenCV's Bayer codes
# are named one pixel off, so a true RGGB mosaic needs COLOR_BayerBG2RGB to come out as RGB.
BAYER_TO_RGB = {
    image_t.PIXEL_FORMAT_BAYER_RGGB: cv2.COLOR_BayerBG2RGB,
    image_t.PIXEL_FORMAT_BAYER_GRBG: cv2.COLOR_BayerGB2RGB,
    image_t.PIXEL_FORMAT_BAYER_GBRG: cv2.COLOR_BayerGR2RGB,
    image_t.PIXEL_FORMAT_BAYER_BGGR: cv2.COLOR_BayerRG2RGB,
}


def _load_republisher_config(config_path: str) -> dict:
    """Load manta_republisher section from camera_config.yaml."""
    try:
        with open(config_path, 'r') as f:
            raw = yaml.safe_load(f)
        return raw.get('manta_republisher', {})
    except Exception as e:
        print(f"Warning: could not load config from {config_path}: {e}")
        return {}


class CameraRepublisher:
    def __init__(self, config_path: str = "camera_config.yaml", decimation_factor: int = 1,
                 lcm_url: str = "udpm://239.255.76.67:7667?ttl=0"):
        self.lcm = lcm.LCM(lcm_url)
        self.decimation_factor = decimation_factor

        cfg = _load_republisher_config(config_path)

        # Position mapping: UMANTA_xyz → MANTA_LEFT/CENTER/RIGHT (or fallback)
        self.camera_mapping: dict = cfg.get('camera_mapping', {})

        # Output resolution — configurable, with sensible defaults
        self.target_width: int = cfg.get('target_width', 1032)
        self.target_height: int = cfg.get('target_height', 772)

        # Per-channel state, created on first message (supports new cameras at runtime)
        self._locks: dict = defaultdict(Lock)
        self._frame_counters: dict = defaultdict(int)

        # Single wildcard subscription catches all UMANTA_* channels
        self.lcm.subscribe("UMANTA_.*", self._on_message)

    def _output_channel(self, channel: str) -> str:
        """Resolve the output channel name, falling back to stripping the leading U."""
        return self.camera_mapping.get(channel, channel[1:])

    def _on_message(self, channel: str, data: bytes):
        """LCM callback — dispatch to a worker thread so the handle loop stays unblocked."""
        t = threading.Thread(
            target=self._process_and_republish,
            args=(channel, data),
            daemon=True,
        )
        t.start()

    def _process_and_republish(self, channel: str, data: bytes):
        try:
            msg = image_t.decode(data)

            with self._locks[channel]:
                self._frame_counters[channel] += 1
                if self._frame_counters[channel] % self.decimation_factor != 0:
                    return

            if msg.pixelformat == image_t.PIXEL_FORMAT_MJPEG:
                img_bgr = cv2.imdecode(np.frombuffer(msg.data, np.uint8), cv2.IMREAD_COLOR)
                img = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
            elif msg.pixelformat == image_t.PIXEL_FORMAT_GRAY:
                img_gray = np.frombuffer(msg.data, dtype=np.uint8).reshape(msg.height, msg.width)
                img = cv2.cvtColor(img_gray, cv2.COLOR_GRAY2RGB)
            elif msg.pixelformat == image_t.PIXEL_FORMAT_RGB:
                img = np.frombuffer(msg.data, dtype=np.uint8).reshape(msg.height, msg.width, 3)
            elif msg.pixelformat == image_t.PIXEL_FORMAT_BGR:
                img_bgr = np.frombuffer(msg.data, dtype=np.uint8).reshape(msg.height, msg.width, 3)
                img = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
            elif msg.pixelformat in BAYER_TO_RGB:
                raw = np.frombuffer(msg.data, dtype=np.uint8).reshape(msg.height, msg.width)
                img = cv2.cvtColor(raw, BAYER_TO_RGB[msg.pixelformat])
            else:
                print(f"Unsupported pixel format: {msg.pixelformat}")
                return

            resized = cv2.resize(img, (self.target_width, self.target_height),
                                 interpolation=cv2.INTER_LINEAR)

            out_msg = image_t()
            out_msg.utime = msg.utime
            out_msg.width = self.target_width
            out_msg.height = self.target_height
            out_msg.row_stride = self.target_width * 3
            out_msg.pixelformat = image_t.PIXEL_FORMAT_RGB
            out_msg.data = resized.tobytes()
            out_msg.size = len(out_msg.data)

            self.lcm.publish(self._output_channel(channel), out_msg.encode())

        except Exception as e:
            print(f"Error processing {channel}: {e}")

    def run(self):
        print("Camera Republisher started")
        print(f"Decimation factor: {self.decimation_factor}")
        print(f"Output resolution: {self.target_width}x{self.target_height}")
        if self.camera_mapping:
            print("Channel mapping (from config):")
            for src, dst in self.camera_mapping.items():
                print(f"  {src} -> {dst}")
        else:
            print("No camera_mapping in config — using fallback: UMANTA_xyz -> MANTA_xyz")
        print("Subscribed to: UMANTA_.*")

        try:
            while True:
                self.lcm.handle()
        except KeyboardInterrupt:
            print("\nShutting down republisher...")


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Camera stream republisher')
    parser.add_argument('--config', default='camera_config.yaml',
                        help='Path to camera_config.yaml')
    parser.add_argument('--decimation', type=int, default=1,
                        help='Decimation factor (1 = no decimation)')
    parser.add_argument('--lcm-url', default='udpm://239.255.76.67:7667?ttl=0',
                        help='LCM bus (override to test on an isolated bus)')
    args = parser.parse_args()

    republisher = CameraRepublisher(config_path=args.config,
                                    decimation_factor=args.decimation,
                                    lcm_url=args.lcm_url)
    republisher.run()


if __name__ == "__main__":
    main()
