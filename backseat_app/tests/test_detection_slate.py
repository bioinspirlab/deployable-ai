import contextlib
import os
import sys
import time
import unittest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

import yaml  # noqa: E402

CFG = os.path.join(_repo, 'backseat_app', 'config', 'app_cfg.yaml')


def _missing_module_stubs():
    # detection_node exits at import if cv2/torch/ultralytics are missing.
    # Stub only the ones that are not importable here.
    import importlib
    from unittest import mock
    stubs = {}
    for name in ('cv2', 'torch', 'ultralytics'):
        try:
            importlib.import_module(name)
        except ImportError:
            stubs[name] = mock.MagicMock()
    return stubs


@contextlib.contextmanager
def detection_node_module():
    """Yield detection_node, stubbing only the deps that are missing here.

    Stubbed imports are confined to the block (patch.dict restores sys.modules). With the
    real deps installed nothing is patched: dropping torch/torchvision from sys.modules and
    re-importing them later in the same process fails (torchvision registers its ops once).
    """
    from unittest import mock
    try:   # filter_boxes imports torchvision; import it once, outside the patch
        import torchvision.ops  # noqa: F401
    except ImportError:
        pass
    stubs = _missing_module_stubs()
    with (mock.patch.dict(sys.modules, stubs) if stubs else contextlib.nullcontext()):
        from backseat_app.detection import detection_node as dn
        yield dn


class FakePublisher:
    def __init__(self):
        self.floats, self.ints, self.published, self.calls = [], [], [], []

    def clear_msg(self):
        self.calls.append('clear_msg')

    def timestamp(self, ts):
        self.calls.append('timestamp')

    def add_float(self, name, val, unit):
        self.floats.append((name, val, unit))

    def add_int(self, name, val, unit):
        self.ints.append((name, val, unit))

    def publish(self, channel):
        self.published.append(channel)


class TestPublishToSlate(unittest.TestCase):
    def test_slate_units_and_values(self):
        with detection_node_module() as dn:
            self._check_publish(dn)

    def _check_publish(self, dn):
        node = dn.DetectionNode.__new__(dn.DetectionNode)
        node.class_names = ['A', 'Nanomia', 'B']
        node.status_target_classes = ['A', 'Nanomia']
        node.slate_channel = 'tethys_slate'
        node.publisher = FakePublisher()
        node.publish_to_slate([0.25, 0.5, 9.0], 42)
        pub = node.publisher
        self.assertEqual(len(pub.floats), 1)
        self.assertEqual(len(pub.ints), 1)
        name, val, unit = pub.floats[0]
        self.assertEqual(name, '_.planktivore_LM_AvgRois')
        self.assertAlmostEqual(float(val), 0.75, places=5)
        self.assertEqual(unit, 'count/s')
        self.assertEqual(pub.ints[0], ('_.planktivore_LM_FrameCount', 42, 'count/s'))
        self.assertEqual(pub.published, ['tethys_slate'])
        self.assertEqual(pub.calls, ['clear_msg', 'timestamp'])


def _targets_msg(names):
    from mwt import class_count_t, per_class_count_t
    msg = per_class_count_t()
    for n in names:
        cc = class_count_t()
        cc.class_name, cc.count = n, 1
        msg.class_counts.append(cc)
    msg.num_classes = len(msg.class_counts)
    return msg.encode()


class TestMissionTargets(unittest.TestCase):
    def test_mission_targets_replace_yaml(self):
        with detection_node_module() as dn:
            node = dn.DetectionNode.__new__(dn.DetectionNode)
            node.class_names = ['Apolemia', 'Nanomia', 'Praya dubia']
            node.status_target_classes = ['Apolemia', 'Praya dubia']
            node.annotator = None
            node._target_classes_handler('TARGET_CLASSES', _targets_msg(['Praya dubia', 'bogus']))
            self.assertEqual(node.status_target_classes, ['Praya dubia'])
            node._target_classes_handler('TARGET_CLASSES', _targets_msg(['bogus']))
            self.assertEqual(node.status_target_classes, ['Praya dubia'])   # nothing valid: keep


class TestAppCfg(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(CFG) as f:
            cls.cfg = yaml.safe_load(f)

    def test_status_interval(self):
        self.assertEqual(self.cfg['detection']['status_interval_s'], 1.0)

    def test_v4_targets(self):
        # The strategy sums the list, so the two filters form one Batho signal.
        self.assertEqual(self.cfg['target_priorities'],
                         ['Bathochordaeus inner filter', 'Bathochordaeus outer filter',
                          'Praya dubia'])

    def test_class_conf_names_are_model_classes(self):
        class_conf = self.cfg['detection']['class_conf']
        self.assertTrue(class_conf)  # guard: empty map would pass vacuously
        names = self.cfg['detection']['status_class_names']
        for name in class_conf:
            self.assertIn(name, names)

    def test_targets_are_model_classes(self):
        targets = self.cfg['target_priorities']
        self.assertTrue(targets)  # guard: empty list would pass vacuously
        names = self.cfg['detection']['status_class_names']
        for t in targets:
            self.assertIn(t, names)

    def test_status_target_class_null(self):
        self.assertIn('status_target_class', self.cfg['detection'])
        self.assertIsNone(self.cfg['detection']['status_target_class'])

    def test_annotate_video_on(self):
        # Boxed-video clips are on for the vehicle (2f5fcdb, Triton62 onboard config).
        self.assertIs(self.cfg['detection']['annotate_video'], True)


class TestAnnotateVideoPath(unittest.TestCase):
    def _path(self, det, cli=None):
        cfg = {'detection': det, 'deployment': {'prefix': 'T61', 'base_path': '/data'}}
        with detection_node_module() as dn:
            return dn.annotate_video_path(cfg, cli)

    def test_off(self):
        self.assertIsNone(self._path({'annotate_video': False}))
        self.assertIsNone(self._path({}))

    def test_cli_overrides_config(self):
        self.assertEqual(self._path({'annotate_video': False}, '/x.mp4'), '/x.mp4')

    def test_explicit_dir(self):
        self.assertEqual(self._path({'annotate_video': True, 'annotate_video_dir': '/v'}),
                         '/v/T61_detections_{utc}.mp4')

    def test_default_dir_in_deployment(self):
        p = self._path({'annotate_video': True, 'annotate_video_dir': None})
        self.assertEqual(p, '/data/T61_detections/T61_detections_{utc}.mp4')


class TestAnnotatorClips(unittest.TestCase):
    def test_clips_rotate_on_minute_boundaries(self):
        import tempfile
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('cv2 not installed')
        from backseat_app.detection.annotator import VideoAnnotator
        with tempfile.TemporaryDirectory() as d:
            ann = VideoAnnotator(os.path.join(d, 'sub', 'c_{utc}.mp4'), 10, ['krill'], clip_s=60)
            img = np.zeros((96, 128, 3), np.uint8)
            t0 = 1793000000 - 1793000000 % 60          # a minute boundary
            for t in (t0 + 1, t0 + 30, t0 + 59.9, t0 + 60, t0 + 61, t0 + 185):
                ann.write(img, None, {}, {}, None, now=t)
            ann.close()
            files = sorted(os.listdir(os.path.join(d, 'sub')))
            stamps = [time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(t0 + k)) for k in (0, 60, 180)]
            self.assertEqual(files, ['c_{}.mp4'.format(s) for s in stamps])
            frames = [int(cv2.VideoCapture(os.path.join(d, 'sub', f)).get(cv2.CAP_PROP_FRAME_COUNT))
                      for f in files]
            self.assertEqual(frames, [3, 2, 1])


if __name__ == '__main__':
    unittest.main()
