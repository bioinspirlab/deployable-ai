"""DETECTION_LIST: per-detection class/conf/box per inferred frame (no GPU, no real LCM)."""
import os
import sys
import unittest
from unittest import mock

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np  # noqa: E402
import yaml  # noqa: E402

from backseat_app.tests.test_detection_slate import detection_node_module  # noqa: E402

LCM_FILE = os.path.join(_repo, 'lcm_types', 'mwt', 'detection_list_t.lcm')
CFG_FILES = [os.path.join(_repo, 'backseat_app', 'config', f)
             for f in ('app_cfg.yaml', 'app_cfg.yaml.ops')]

NAMES = {0: 'Apolemia', 1: 'Nanomia bijuga', 2: 'krill'}


class FakeTensor:
    """Stands in for a torch tensor: .tolist() and the .cpu().numpy() the count code uses."""
    def __init__(self, values):
        self.values = values

    def __getitem__(self, k):          # slicing, like a real tensor
        return FakeTensor(self.values[k])

    def tolist(self):
        return [list(v) if isinstance(v, (list, tuple)) else v for v in self.values]

    def cpu(self):
        return self

    def numpy(self):
        return np.array(self.values)

    def __len__(self):
        return len(self.values)


class FakeBoxes:
    def __init__(self, cls, conf, xyxyn):
        self.cls, self.conf, self.xyxyn = FakeTensor(cls), FakeTensor(conf), FakeTensor(xyxyn)
        self.xyxy = self.xyxyn      # pixel corners; the IoU is the same for these tests

    def __len__(self):
        return len(self.cls)


class FakeResult:
    def __init__(self, cls, conf, xyxyn, inference_ms=20.0):
        self.boxes = FakeBoxes(cls, conf, xyxyn)
        self.speed = {'inference': inference_ms}

    def __getitem__(self, idx):
        """Box subset by a list of indices, like ultralytics Results[idx]."""
        b = self.boxes
        return FakeResult([b.cls.values[i] for i in idx], [b.conf.values[i] for i in idx],
                          [b.xyxyn.values[i] for i in idx], self.speed['inference'])


class FakeModel:
    """Callable like an ultralytics YOLO; returns one queued result per call."""
    def __init__(self, results):
        self.names = dict(NAMES)
        self.queue = list(results)
        self.calls = 0

    def to(self, device):
        return self

    def __call__(self, img, **kw):
        self.calls += 1
        return [self.queue.pop(0)]


class FakeLC:
    def __init__(self):
        self.published = []   # (channel, bytes)

    def subscribe(self, channel, handler):
        pass

    def publish(self, channel, data):
        self.published.append((channel, data))


def _two_boxes():
    return FakeResult([1.0, 0.0], [0.91, 0.42],
                      [[0.1, 0.2, 0.3, 0.4], [0.5, 0.6, 0.7, 0.8]])


def _empty():
    return FakeResult([], [], [])


class TestDetectionListType(unittest.TestCase):
    def test_lcm_definition_exists(self):
        self.assertTrue(os.path.isfile(LCM_FILE), LCM_FILE)
        with open(LCM_FILE) as f:
            text = f.read()
        self.assertIn('package mwt;', text)
        self.assertIn('struct detection_list_t', text)

    def test_exported_from_mwt(self):
        import mwt
        self.assertTrue(hasattr(mwt, 'detection_list_t'))
        # existing exports still there
        for name in ('class_count_t', 'detection_status_t', 'image_t', 'per_class_count_t'):
            self.assertTrue(hasattr(mwt, name), name)

    def _roundtrip(self, msg):
        from mwt import detection_list_t
        return detection_list_t.decode(msg.encode())

    def test_roundtrip_two(self):
        from mwt import detection_list_t
        m = detection_list_t()
        m.utime, m.seq, m.inference_hz, m.n = 1731234567890123, 7, 12.5, 2
        m.class_name = ['Apolemia', 'Nanomia bijuga']
        m.conf = [0.91, 0.42]
        m.x0, m.y0, m.x1, m.y1 = [0.1, 0.5], [0.2, 0.6], [0.3, 0.7], [0.4, 0.8]
        d = self._roundtrip(m)
        self.assertEqual(d.utime, 1731234567890123)
        self.assertEqual(d.seq, 7)
        self.assertAlmostEqual(d.inference_hz, 12.5, places=5)
        self.assertEqual(d.n, 2)
        self.assertEqual(list(d.class_name), ['Apolemia', 'Nanomia bijuga'])
        for field in ('conf', 'x0', 'y0', 'x1', 'y1'):
            got, want = list(getattr(d, field)), getattr(m, field)
            self.assertEqual(len(got), 2, field)
            for g, w in zip(got, want):
                self.assertAlmostEqual(g, w, places=5, msg=field)

    def test_roundtrip_empty(self):
        from mwt import detection_list_t
        m = detection_list_t()
        m.utime, m.seq, m.inference_hz, m.n = 42, 0, 0.0, 0
        d = self._roundtrip(m)
        self.assertEqual((d.utime, d.seq, d.n), (42, 0, 0))
        for field in ('class_name', 'conf', 'x0', 'y0', 'x1', 'y1'):
            self.assertEqual(list(getattr(d, field)), [], field)


class TestBuildDetectionList(unittest.TestCase):
    def test_maps_names_and_keeps_order(self):
        with detection_node_module() as dn:
            msg = dn.build_detection_list(_two_boxes(), 123, 5, 50.0, NAMES)
        self.assertEqual((msg.utime, msg.seq, msg.n), (123, 5, 2))
        self.assertAlmostEqual(msg.inference_hz, 50.0)
        self.assertEqual(list(msg.class_name), ['Nanomia bijuga', 'Apolemia'])
        np.testing.assert_allclose(msg.conf, [0.91, 0.42], rtol=1e-6)
        np.testing.assert_allclose(msg.x0, [0.1, 0.5], rtol=1e-6)
        np.testing.assert_allclose(msg.y0, [0.2, 0.6], rtol=1e-6)
        np.testing.assert_allclose(msg.x1, [0.3, 0.7], rtol=1e-6)
        np.testing.assert_allclose(msg.y1, [0.4, 0.8], rtol=1e-6)
        msg.encode()   # encodable as built

    def test_numpy_inputs(self):
        r = _two_boxes()
        r.boxes.cls, r.boxes.conf = np.array([2.0, 1.0]), np.array([0.5, 0.25])
        r.boxes.xyxyn = np.array([[0.0, 0.0, 1.0, 1.0], [0.25, 0.25, 0.75, 0.75]])
        with detection_node_module() as dn:
            msg = dn.build_detection_list(r, 1, 0, 0.0, NAMES)
        self.assertEqual(list(msg.class_name), ['krill', 'Nanomia bijuga'])
        np.testing.assert_allclose(msg.x1, [1.0, 0.75])

    def test_empty_boxes(self):
        with detection_node_module() as dn:
            msg = dn.build_detection_list(_empty(), 9, 3, 1.0, NAMES)
            none_boxes = FakeResult([], [], [])
            none_boxes.boxes = None
            msg2 = dn.build_detection_list(none_boxes, 9, 4, 1.0, NAMES)
            msg3 = dn.build_detection_list(None, 9, 5, 1.0, NAMES)
        for m in (msg, msg2, msg3):
            self.assertEqual(m.n, 0)
            self.assertEqual(list(m.class_name), [])
            self.assertEqual(list(m.conf), [])
            m.encode()
        self.assertEqual((msg.utime, msg.seq), (9, 3))

    def test_clamps_n(self):
        k = 32767 + 5
        r = FakeResult([0.0] * k, [0.5] * k, [[0.0, 0.0, 1.0, 1.0]] * k)
        with detection_node_module() as dn:
            msg = dn.build_detection_list(r, 1, 0, 0.0, NAMES)
        self.assertEqual(msg.n, 32767)
        self.assertEqual(len(msg.class_name), 32767)
        self.assertEqual(len(msg.y1), 32767)
        msg.encode()


class TestNodePublishes(unittest.TestCase):
    def _node(self, dn, results):
        lc = FakeLC()
        cfg = {'detection': {'weights': 'fake.pt'}, 'target_priorities': ['Apolemia']}
        model = FakeModel(results)
        with mock.patch.object(dn, 'YOLO', return_value=model):
            node = dn.DetectionNode(lc, cfg)
        return node, lc

    def _img(self, dn, utime):
        msg = dn.image_t()
        msg.utime = utime
        msg.width, msg.height = 4, 2
        msg.pixelformat = dn.image_t.PIXEL_FORMAT_GRAY
        msg.data = bytes(8)
        msg.size = 8
        return msg

    def _frame(self, node, dn, utime):
        node.latest_image = self._img(dn, utime)
        node.process_pending_images()

    def test_publishes_next_to_per_class_count(self):
        with detection_node_module() as dn:
            node, lc = self._node(dn, [_two_boxes(), _empty()])
            self._frame(node, dn, 1000)
            self._frame(node, dn, 2000)
            from mwt import detection_list_t, per_class_count_t
        channels = [c for c, _ in lc.published]
        self.assertEqual(channels, ['PER_CLASS_COUNT', 'DETECTION_LIST'] * 2)
        pcc = [per_class_count_t.decode(b) for c, b in lc.published if c == 'PER_CLASS_COUNT']
        dl = [detection_list_t.decode(b) for c, b in lc.published if c == 'DETECTION_LIST']
        self.assertEqual([m.utime for m in dl], [1000, 2000])
        self.assertEqual([m.timestamp for m in pcc], [m.utime for m in dl])
        self.assertEqual([m.seq for m in dl], [0, 1])
        self.assertEqual([m.n for m in dl], [2, 0])   # empty frame still published
        self.assertEqual(list(dl[0].class_name), ['Nanomia bijuga', 'Apolemia'])
        self.assertAlmostEqual(dl[0].conf[0], 0.91, places=5)
        self.assertAlmostEqual(dl[0].inference_hz, 50.0, places=3)
        # PER_CLASS_COUNT content unchanged by the new message
        self.assertEqual(sorted((c.class_name, c.count) for c in pcc[0].class_counts),
                         [('Apolemia', 1), ('Nanomia bijuga', 1)])
        self.assertEqual(pcc[1].num_classes, 0)

    def test_channel_from_cfg(self):
        with detection_node_module() as dn:
            lc = FakeLC()
            cfg = {'detection': {}, 'lcm_detection_list_channel': 'DL_TEST'}
            with mock.patch.object(dn, 'YOLO', return_value=FakeModel([_empty()])):
                node = dn.DetectionNode(lc, cfg)
            self._frame(node, dn, 5)
        self.assertEqual([c for c, _ in lc.published], ['PER_CLASS_COUNT', 'DL_TEST'])

    def test_build_failure_does_not_break_counts(self):
        with detection_node_module() as dn:
            node, lc = self._node(dn, [_two_boxes(), _two_boxes(), _empty()])
            with mock.patch.object(dn, 'build_detection_list',
                                   side_effect=RuntimeError('boom')) as bad, \
                    self.assertLogs('Detection', level='WARNING') as logs:
                self._frame(node, dn, 1000)
                self._frame(node, dn, 2000)
            self.assertEqual(bad.call_count, 2)   # the failing path really ran
            self._frame(node, dn, 3000)           # recovers afterwards
            from mwt import detection_list_t
        channels = [c for c, _ in lc.published]
        self.assertEqual(channels, ['PER_CLASS_COUNT', 'PER_CLASS_COUNT',
                                    'PER_CLASS_COUNT', 'DETECTION_LIST'])
        self.assertEqual(node.frame_count, 3)
        self.assertEqual(node.accumulated_counts['Apolemia'], 2)
        # logged once, not once per frame
        self.assertEqual(len([r for r in logs.records if 'DETECTION_LIST' in r.getMessage()]), 1)
        # seq counts inferred frames even when building failed
        self.assertEqual(detection_list_t.decode(lc.published[-1][1]).seq, 2)

    def test_publish_failure_does_not_break_counts(self):
        with detection_node_module() as dn:
            node, lc = self._node(dn, [_two_boxes()])
            real = lc.publish

            def flaky(channel, data):
                if channel == 'DETECTION_LIST':
                    raise OSError('send failed')
                real(channel, data)
            lc.publish = flaky
            with self.assertLogs('Detection', level='WARNING'):
                self._frame(node, dn, 1000)
        self.assertEqual([c for c, _ in lc.published], ['PER_CLASS_COUNT'])


V4 = {0: 'Bathochordaeus inner filter', 1: 'krill', 2: 'Praya dubia'}
INNER, KRILL, PRAYA = 0.0, 1.0, 2.0
BOX_A = [0.10, 0.10, 0.50, 0.50]
BOX_A2 = [0.12, 0.10, 0.52, 0.50]     # IoU with BOX_A = 0.36 / 0.44 = 0.82
BOX_B = [0.60, 0.60, 0.90, 0.90]      # no overlap with BOX_A


def _kept(result):
    """(class name, conf) of each box, rounded, in result order."""
    b = result.boxes
    return [(V4[int(c)], round(float(p), 2)) for c, p in zip(b.cls.tolist(), b.conf.tolist())]


class TestFilterBoxes(unittest.TestCase):
    """filter_boxes: same-class merge (batched NMS) then a per-class conf floor."""

    def _filter(self, result, class_conf=None, conf_default=0.30):
        with detection_node_module() as dn:
            if isinstance(dn.torch, mock.MagicMock):
                self.skipTest('torch not installed')
            return dn.filter_boxes(result, V4, conf_default, class_conf or {})

    def test_same_class_overlap_keeps_higher_conf(self):
        r = FakeResult([KRILL, KRILL, KRILL], [0.60, 0.90, 0.50], [BOX_A, BOX_A2, BOX_B])
        self.assertEqual(_kept(self._filter(r)), [('krill', 0.90), ('krill', 0.50)])

    def test_different_classes_same_place_both_kept(self):
        r = FakeResult([KRILL, PRAYA], [0.60, 0.90], [BOX_A, BOX_A])
        self.assertEqual(_kept(self._filter(r)), [('krill', 0.60), ('Praya dubia', 0.90)])

    def test_class_conf_applies_only_to_its_class(self):
        r = FakeResult([INNER, KRILL, INNER], [0.80, 0.80, 0.86], [BOX_A, BOX_A, BOX_B])
        out = self._filter(r, {'Bathochordaeus inner filter': 0.85})
        self.assertEqual(_kept(out), [('krill', 0.80), ('Bathochordaeus inner filter', 0.86)])

    def test_no_class_conf_global_conf_decides(self):
        # The model applies conf_default already; filter_boxes repeats it for every
        # class that has no class_conf entry.
        r = FakeResult([INNER, KRILL, INNER], [0.80, 0.25, 0.35], [BOX_A, BOX_A, BOX_B])
        self.assertEqual(_kept(self._filter(r)),
                         [('Bathochordaeus inner filter', 0.80),
                          ('Bathochordaeus inner filter', 0.35)])

    def test_nothing_removed_returns_same_result(self):
        r = _two_boxes()
        self.assertIs(self._filter(r), r)

    def test_nms_failure_keeps_boxes_and_applies_floor(self):
        # A missing or broken torchvision NMS op must not stop the detector.
        r = FakeResult([INNER, KRILL, KRILL], [0.80, 0.80, 0.90], [BOX_A, BOX_A, BOX_A2])
        with detection_node_module() as dn:
            if isinstance(dn.torch, mock.MagicMock):
                self.skipTest('torch not installed')
            with mock.patch('torchvision.ops.batched_nms', side_effect=RuntimeError('no op')), \
                    mock.patch.object(dn, '_nms_warned', False), \
                    self.assertLogs('Detection', level='WARNING') as logs:
                out = dn.filter_boxes(r, V4, 0.30, {'Bathochordaeus inner filter': 0.85})
                dn.filter_boxes(r, V4, 0.30, {})
        self.assertEqual(_kept(out), [('krill', 0.80), ('krill', 0.90)])   # duplicates kept
        nms_logs = [x for x in logs.records if 'merge' in x.getMessage()]
        self.assertEqual(len(nms_logs), 1)                                  # once per process
        self.assertIsNotNone(nms_logs[0].exc_info)

    def test_empty_and_none_pass_through(self):
        empty = _empty()
        self.assertIs(self._filter(empty), empty)
        self.assertIsNone(self._filter(None))


class TestNodeFilters(unittest.TestCase):
    """The node counts and publishes the filtered boxes."""
    _img = TestNodePublishes._img
    _frame = TestNodePublishes._frame

    def _v4_node(self, dn, results, det=None):
        lc = FakeLC()
        model = FakeModel(results)
        model.names = dict(V4)
        cfg = {'detection': dict({'weights': 'fake.pt'}, **(det or {})),
               'target_priorities': ['Bathochordaeus inner filter']}
        with mock.patch.object(dn, 'YOLO', return_value=model):
            node = dn.DetectionNode(lc, cfg)
        return node, lc

    def test_default_class_list_is_model_names(self):
        with detection_node_module() as dn:
            node, _ = self._v4_node(dn, [])
        self.assertEqual(node.class_names, list(V4.values()))
        self.assertEqual(node.status_target_classes, ['Bathochordaeus inner filter'])

    def test_counts_and_detection_list_use_filtered_boxes(self):
        r = FakeResult([KRILL, KRILL, INNER, INNER], [0.60, 0.90, 0.80, 0.90],
                       [BOX_A, BOX_A2, BOX_B, BOX_A])
        with detection_node_module() as dn:
            if isinstance(dn.torch, mock.MagicMock):
                self.skipTest('torch not installed')
            node, lc = self._v4_node(dn, [r], {'class_conf': {'Bathochordaeus inner filter': 0.85}})
            self._frame(node, dn, 1000)
            from mwt import detection_list_t, per_class_count_t
        pcc = per_class_count_t.decode(lc.published[0][1])
        dl = detection_list_t.decode(lc.published[1][1])
        self.assertEqual(sorted((c.class_name, c.count) for c in pcc.class_counts),
                         [('Bathochordaeus inner filter', 1), ('krill', 1)])
        self.assertEqual(list(dl.class_name), ['krill', 'Bathochordaeus inner filter'])
        np.testing.assert_allclose(dl.conf, [0.90, 0.90], rtol=1e-6)

    def test_warns_for_names_not_in_model(self):
        with detection_node_module() as dn, \
                self.assertLogs('Detection', level='WARNING') as logs:
            self._v4_node(dn, [], {'status_class_names': ['krill', 'Nanomia bijuga']})
        text = '\n'.join(r.getMessage() for r in logs.records)
        self.assertIn('Nanomia bijuga', text)
        self.assertIn('not in the model', text)

    def test_warns_for_class_conf_names_not_in_model(self):
        with detection_node_module() as dn, \
                self.assertLogs('Detection', level='WARNING') as logs:
            self._v4_node(dn, [], {'class_conf': {'Bathochordaeus filter': 0.85}})
        text = '\n'.join(r.getMessage() for r in logs.records if 'not in the model' in r.getMessage())
        self.assertIn('Bathochordaeus filter', text)


class TestCfg(unittest.TestCase):
    def test_key_in_both_cfgs(self):
        for path in CFG_FILES:
            with open(path) as f:
                cfg = yaml.safe_load(f)
            self.assertEqual(cfg.get('lcm_detection_list_channel'), 'DETECTION_LIST', path)


if __name__ == '__main__':
    unittest.main()
