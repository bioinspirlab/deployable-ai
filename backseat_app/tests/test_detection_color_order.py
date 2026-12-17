import os
import sys
import unittest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np  # noqa: E402

from backseat_app.tests.test_detection_slate import detection_node_module  # noqa: E402


class TestReconstructImageIsBGR(unittest.TestCase):
    """Ultralytics treats numpy input as BGR; the node must hand it BGR whatever the source."""

    def _reconstruct(self, pixelformat, data, shape):
        from unittest import mock
        with detection_node_module() as dn:
            if isinstance(dn.cv2, mock.MagicMock):
                self.skipTest('cv2 not installed')
            node = dn.DetectionNode.__new__(dn.DetectionNode)
            msg = dn.image_t()
            msg.height, msg.width = shape[:2]
            msg.pixelformat = getattr(dn.image_t, pixelformat)
            msg.data = data.tobytes()
            return node._reconstruct_image(msg)

    def test_rgb_message_becomes_bgr(self):
        rgb = np.zeros((4, 6, 3), np.uint8)
        rgb[..., 0] = 200                      # pure red, RGB order (manta_republisher)
        out = self._reconstruct('PIXEL_FORMAT_RGB', rgb, rgb.shape)
        self.assertEqual(out[0, 0].tolist(), [0, 0, 200])

    def test_bgr_message_stays_bgr(self):
        bgr = np.zeros((4, 6, 3), np.uint8)
        bgr[..., 2] = 200                      # pure red, BGR order (video_republisher)
        out = self._reconstruct('PIXEL_FORMAT_BGR', bgr, bgr.shape)
        self.assertEqual(out[0, 0].tolist(), [0, 0, 200])


if __name__ == '__main__':
    unittest.main()
