#!/usr/bin/env python

import os
import sys
import time
import argparse
import logging
import signal
import threading
from collections import Counter

import lcm
import numpy as np

from lrauv.LCM.Publisher import LcmPublisher

try:
    import cv2
    import torch
    from ultralytics import YOLO
except ImportError as exc:
    raise SystemExit("Detection deps missing. Install with: pip install '.[detection]'") from exc

_triton_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
_lcm_types_dir = os.path.join(_triton_dir, 'lcm_types')
if _lcm_types_dir not in sys.path:
    sys.path.insert(0, _lcm_types_dir)
from mwt import image_t, class_count_t, per_class_count_t, detection_status_t, detection_list_t

logger = logging.getLogger('Detection')
DEVICE = 'cuda:0' if torch.cuda.is_available() else 'cpu'

DETECTION_LIST_MAX = 32767          # detection_list_t.n is int16_t
DETECTION_LIST_LOG_EVERY = 100      # log one in every N DETECTION_LIST failures
_nms_warned = False                 # filter_boxes logs an NMS failure once per process


def _as_list(x):
    """torch tensor / numpy array / sequence -> plain python list."""
    return x.tolist() if hasattr(x, 'tolist') else list(x)


def build_detection_list(results0, utime, seq, inference_hz, names):
    """One detection_list_t from an ultralytics Results (results[0]); None/no boxes -> n=0.

    Boxes keep the model's order; class names come from `names` (model.names) like the
    per-class counts. Box corners are normalised xyxyn.
    """
    msg = detection_list_t()
    msg.utime = int(utime)
    msg.seq = int(seq)
    msg.inference_hz = float(inference_hz)
    boxes = getattr(results0, 'boxes', None) if results0 is not None else None
    if boxes is None or len(boxes) == 0:
        msg.n = 0
        return msg
    cls = _as_list(boxes.cls[:DETECTION_LIST_MAX])
    conf = _as_list(boxes.conf[:DETECTION_LIST_MAX])
    xyxyn = _as_list(boxes.xyxyn[:DETECTION_LIST_MAX])
    if not len(cls) == len(conf) == len(xyxyn):
        raise ValueError("boxes cls/conf/xyxyn lengths differ: %d/%d/%d"
                         % (len(cls), len(conf), len(xyxyn)))
    msg.n = len(cls)
    msg.class_name = [str(names[int(c)]) for c in cls]
    msg.conf = [float(c) for c in conf]
    msg.x0 = [float(b[0]) for b in xyxyn]
    msg.y0 = [float(b[1]) for b in xyxyn]
    msg.x1 = [float(b[2]) for b in xyxyn]
    msg.y1 = [float(b[3]) for b in xyxyn]
    return msg


def filter_boxes(result, names, conf_default, class_conf, iou=0.5):
    """Merge same-class duplicates, then apply a per-class confidence floor.

    Step 1: per-class NMS at `iou`. Of two overlapping boxes of one class, the box with
    the higher conf stays. Boxes of different classes do not suppress each other.
    Step 2: a box stays only if its conf >= class_conf.get(name, conf_default). The model
    already drops boxes below conf_default, so only the classes in class_conf change.
    If the NMS op fails, step 1 is skipped (all boxes stay) and step 2 still applies.
    Returns `result` when no box is removed, else result[kept] in the model's box order.
    """
    global _nms_warned
    boxes = getattr(result, 'boxes', None) if result is not None else None
    if boxes is None or len(boxes) == 0:
        return result
    cls = [int(c) for c in _as_list(boxes.cls)]
    conf = [float(c) for c in _as_list(boxes.conf)]
    xyxy = torch.tensor(_as_list(boxes.xyxy), dtype=torch.float32).reshape(-1, 4)
    try:   # torchvision is an ultralytics dependency; its NMS op may be missing on Jetson
        from torchvision.ops import batched_nms
        keep = batched_nms(xyxy, torch.tensor(conf), torch.tensor(cls), iou).tolist()
    except Exception:
        keep = range(len(cls))
        if not _nms_warned:
            _nms_warned = True
            logger.warning("torchvision NMS failed; duplicate merge is off", exc_info=True)
    keep = sorted(i for i in keep if conf[i] >= class_conf.get(names[cls[i]], conf_default))
    return result if len(keep) == len(cls) else result[keep]


class DetectionNode:
    """Subscribes to camera images, runs YOLO, publishes per-class counts."""
    def __init__(self, lcm_instance, cfg):
        self.lc = lcm_instance
        det = cfg.get('detection', {})
        self.cam_channel = det.get('cam_channel', 'MANTA_LEFT')
        self.output_channel = cfg.get('lcm_per_class_count_channel', 'PER_CLASS_COUNT')
        self.detection_list_channel = cfg.get('lcm_detection_list_channel', 'DETECTION_LIST')
        self.detection_seq = 0             # inferred-frame counter for detection_list_t.seq
        self.detection_list_errors = 0
        self.conf = det.get('conf', 0.30)
        self.class_conf = det.get('class_conf') or {}   # {class name: conf floor}
        self.imgsz = det.get('imgsz', 960)

        weights = det.get('weights', 'best.pt')
        self.model = YOLO(weights)
        self.model.to(DEVICE)

        self.latest_image = None
        self.image_lock = threading.Lock()
        self.lc.subscribe(self.cam_channel, self._cam_handler)

        self.publish_status = det.get('publish_status', True)
        self.status_interval_s = det.get('status_interval_s', 10.0)
        self.status_channel = det.get('detection_status_channel', 'DETECTION_STATUS')
        self.slate_channel = cfg.get('lcm_data_pub_channel', 'tethys_slate')
        self.publisher = LcmPublisher(lcm_instance)
        self.class_names = det.get('status_class_names') or list(self.model.names.values())

        # Slate status species: which classes' detection rates get SUMMED into
        # the _.planktivore_LM_AvgRois slate value. Precedence:
        #   detection.status_target_class  (str -> one class, list -> those)
        #   -> top-level target_priorities (so the slate tracks what the
        #      strategy reacts to)
        #   -> [] (publish 0.0, with a warning).
        status_target = det.get('status_target_class')
        if isinstance(status_target, str):
            resolved = [status_target]
        elif status_target:                       # non-empty list
            resolved = list(status_target)
        else:                                      # None / empty -> fall back
            resolved = list(cfg.get('target_priorities', []) or [])
        # Drop names the detector can't report, so a typo degrades to a smaller
        # sum instead of crashing the index lookup at publish time.
        self.status_target_classes = [n for n in resolved if n in self.class_names]
        unknown = [n for n in resolved if n not in self.class_names]
        if unknown:
            logger.warning("status_target_class names not in status_class_names, "
                           "ignoring: %s", unknown)
        if not self.status_target_classes:
            logger.warning("No valid slate status classes resolved; "
                           "_.planktivore_LM_AvgRois will be 0.0")
        # A name the model does not have always counts 0. Show it at startup.
        model_names = set(self.model.names.values())
        configured = self.class_names + resolved + list(self.class_conf)
        missing = [n for n in dict.fromkeys(configured) if n not in model_names]
        if missing:
            logger.warning("Configured class names not in the model's classes (count 0): %s",
                           missing)
        # The backseat repeats the mission's _.bs_target_species classes here after it
        # latches; they replace the YAML list (and status_target_class) for LM_AvgRois.
        self.lc.subscribe(cfg.get('lcm_target_classes_channel', 'TARGET_CLASSES'),
                          self._target_classes_handler)

        self.accumulated_counts = {name: 0 for name in self.class_names}
        self.frame_count = 0
        self.last_quantify_time = time.time()

        # Optional boxed-video output (--annotate-video); None = off.
        self.annotator = None
        self.last_status = None   # latest slate values, shown on the annotated video

        logger.info("DetectionNode online: %s -> %s on %s (classes: %s)",
                    self.cam_channel, self.output_channel, DEVICE,
                    list(self.model.names.values()))
        logger.info("Slate status (_.planktivore_LM_AvgRois) aggregates: %s",
                    self.status_target_classes)

    # decode incoming images
    def _cam_handler(self, channel, data):
        msg = image_t.decode(data)
        with self.image_lock:
            self.latest_image = msg

    def _target_classes_handler(self, channel, data):
        """Switch the LM_AvgRois classes to the mission targets the backseat latched."""
        try:
            msg = per_class_count_t.decode(data)
        except ValueError:
            return
        names = [cc.class_name for cc in msg.class_counts if cc.class_name in self.class_names]
        if not names or names == self.status_target_classes:
            return
        self.status_target_classes = names
        if self.annotator is not None:
            self.annotator.target_classes = set(names)
        logger.info("Slate status (_.planktivore_LM_AvgRois) aggregates (mission): %s", names)

    # reconstruct the image from the LCM message into a BGR (or gray) numpy array for YOLO.
    # Ultralytics treats numpy input as BGR (like cv2.imread); feeding RGB swaps R/B and on
    # Triton frames cuts krill detections ~20x (5 vs 102 on a real Cam1 frame).
    def _reconstruct_image(self, image_msg):
        if not image_msg:
            return None
        if image_msg.pixelformat == image_t.PIXEL_FORMAT_GRAY:
            shape = (image_msg.height, image_msg.width)
        else:
            shape = (image_msg.height, image_msg.width, 3)
        img = np.frombuffer(image_msg.data, dtype=np.uint8).reshape(shape)
        if image_msg.pixelformat == image_t.PIXEL_FORMAT_RGB:   # manta_republisher output
            img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        return img

    # run YOLO on the image
    def _count_classes(self, image_msg):
        self._last_result = None
        img = self._reconstruct_image(image_msg)
        if img is None:
            return Counter(), 0.0
        results = self.model(img, verbose=False, conf=self.conf, imgsz=self.imgsz, device=DEVICE)
        if results:   # counts, DETECTION_LIST and the annotator all use the filtered boxes
            results[0] = filter_boxes(results[0], self.model.names, self.conf, self.class_conf)
        self._last_result = results[0] if results else None   # for the DETECTION_LIST publish
        if self.annotator is not None:
            self._last_frame = (img, results[0] if results else None)
        inference_ms = results[0].speed.get('inference', 0.0) if results else 0.0
        inference_hz = 1000.0 / inference_ms if inference_ms > 0 else 0.0
        if not results or results[0].boxes is None or len(results[0].boxes) == 0:
            return Counter(), inference_hz
        ids = results[0].boxes.cls.cpu().numpy().astype(int)
        return Counter(self.model.names[i] for i in ids), inference_hz

    # process the latest image (if any) and publish counts
    def process_pending_images(self):
        with self.image_lock:
            img_msg, self.latest_image = self.latest_image, None
        if not img_msg:
            return

        counts, inference_hz = self._count_classes(img_msg)
        self.frame_count += 1
        for name, count in counts.items():
            self.accumulated_counts[name] = self.accumulated_counts.get(name, 0) + count

        msg = per_class_count_t()
        msg.timestamp = img_msg.utime
        msg.inference_hz = inference_hz
        msg.class_counts = []
        for name, count in counts.items():
            cc = class_count_t()
            cc.class_name = name
            cc.count = int(count)
            msg.class_counts.append(cc)
        msg.num_classes = len(msg.class_counts)
        self.lc.publish(self.output_channel, msg.encode())
        logger.debug("counts=%s @ %.1f Hz", dict(counts), inference_hz)
        self._publish_detection_list(img_msg.utime, inference_hz)

        if self.annotator is not None:
            img, result = self._last_frame
            status = None
            if self.last_status is not None:
                status = dict(self.last_status, interval_s=self.status_interval_s,
                              age_s=time.time() - self.last_status['time'])
            self.annotator.write(img, result, self.model.names, counts, status)

    def _publish_detection_list(self, utime, inference_hz):
        """Per-detection message for the inferred frame. Not flight-critical: any failure
        is logged (first, then one in DETECTION_LIST_LOG_EVERY) and swallowed."""
        seq = self.detection_seq
        self.detection_seq += 1
        try:
            msg = build_detection_list(getattr(self, '_last_result', None), utime, seq,
                                       inference_hz, self.model.names)
            self.lc.publish(self.detection_list_channel, msg.encode())
        except Exception:
            if self.detection_list_errors % DETECTION_LIST_LOG_EVERY == 0:
                logger.warning("%s publish failed (%d failures so far)",
                               self.detection_list_channel, self.detection_list_errors + 1,
                               exc_info=True)
            self.detection_list_errors += 1

    # ------------------------------------------------------------------
    # Periodic status (frontseat fallback)
    # ------------------------------------------------------------------
    def quantify_images(self, accumulated_counts, elapsed_time):
        """Convert accumulated counts into a detection rate (#/sec), ordered by class_names."""
        if elapsed_time <= 0:
            return np.zeros(len(self.class_names))
        counts_array = np.array([accumulated_counts.get(name, 0) for name in self.class_names])
        return counts_array / elapsed_time

    def get_and_reset_counts(self):
        """Return (counts, elapsed_s, frames) for the interval, then reset."""
        elapsed = time.time() - self.last_quantify_time
        counts_copy = self.accumulated_counts.copy()
        frames = self.frame_count
        self.last_quantify_time = time.time()
        self.accumulated_counts = {name: 0 for name in self.class_names}
        self.frame_count = 0
        return counts_copy, elapsed, frames

    def publish_detection_status(self, frame_count, accumulated_counts):
        """Publish frame count + accumulated counts on the DETECTION_STATUS channel."""
        msg = detection_status_t()
        msg.timestamp = int(time.time() * 1e6)
        msg.frame_count = frame_count
        msg.class_counts = []
        for name, count in accumulated_counts.items():
            if count > 0:
                cc = class_count_t()
                cc.class_name = name
                cc.count = int(count)
                msg.class_counts.append(cc)
        msg.num_classes = len(msg.class_counts)
        self.lc.publish(self.status_channel, msg.encode())

    def publish_to_slate(self, rates, frame_count):
        """Publish aggregate target-class rate + frame count to the slate (frontseat fallback).

        concentration = sum of the per-class rates (#/s) over status_target_classes,
        which defaults to the strategy's target_priorities (see __init__) and follows
        the mission's targets once the backseat latches them.
        """
        concentration = sum(
            float(rates[self.class_names.index(name)])
            for name in self.status_target_classes
            if self.class_names.index(name) < len(rates)
        )
        self.publisher.clear_msg()
        self.publisher.timestamp(int(time.time() * 1000))
        # Units match triton-detection save_counts.py v1.5.2026 (54e46d9), the last
        # frontseat contract known to work (June 2026). Do not use 'n/a'.
        self.publisher.add_float('_.planktivore_LM_AvgRois',
                                 val=np.float32(concentration), unit='count/s')
        self.publisher.add_int('_.planktivore_LM_FrameCount',
                               val=int(frame_count), unit='count/s')
        self.publisher.publish(self.slate_channel)
        self.last_status = {'avg_rois': concentration, 'frame_count': int(frame_count),
                            'time': time.time()}


def _raise_keyboard_interrupt(signum, frame):
    raise KeyboardInterrupt


def annotate_video_path(cfg, cli_path=None):
    """Boxed-video output, or None when off. The CLI path (one file) wins; otherwise
    detection.annotate_video enables it as a '{utc}' file template in annotate_video_dir
    (default: a {prefix}_detections folder beside the deployment's camera/LCM output)."""
    if cli_path:
        return cli_path
    det = cfg.get('detection', {})
    if not det.get('annotate_video', False):
        return None
    dep = cfg.get('deployment', {})
    prefix = dep.get('prefix', 'Triton')
    out_dir = det.get('annotate_video_dir') or os.path.join(
        dep.get('base_path', '.'), f"{prefix}_detections")
    return os.path.join(out_dir, f"{prefix}_detections_{{utc}}.mp4")


def main():
    try:
        import importlib.resources as ilr
        ilr.files
    except AttributeError:
        import importlib_resources as ilr
    from lrauv.config.AppConfig import read_config

    default_cfg = ilr.files('backseat_app.config').joinpath('app_cfg.yaml')
    parser = argparse.ArgumentParser(description='Runs the YOLO detection sensor (real camera).')
    parser.add_argument('-c', '--config', default=default_cfg, type=str, help='path to app config file')
    parser.add_argument('--weights', default=None, type=str, help='override the YOLO weights path')
    # Test overrides (e.g. scripts/run_sim_detection_test.sh); unset = use the config.
    parser.add_argument('--lcm-url', default=None, help='override lcm_url')
    parser.add_argument('--cam-channel', default=None, help='override detection.cam_channel')
    parser.add_argument('--status-target-class', nargs='+', default=None, metavar='CLASS',
                        help='override detection.status_target_class (classes summed into '
                             '_.planktivore_LM_AvgRois)')
    parser.add_argument('--annotate-video', default=None, metavar='PATH',
                        help='write an .mp4 of inferred frames with boxes and the LM_AvgRois value '
                             '(overrides detection.annotate_video / annotate_video_path)')
    parser.add_argument('--annotate-fps', default=None, type=float,
                        help='frame rate of that video (overrides detection.annotate_fps)')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(message)s')
    cfg = read_config(args.config)
    det = cfg.setdefault('detection', {})
    if args.weights:
        det['weights'] = args.weights
    if args.lcm_url:
        cfg['lcm_url'] = args.lcm_url
    if args.cam_channel:
        det['cam_channel'] = args.cam_channel
    if args.status_target_class:
        det['status_target_class'] = args.status_target_class
        # The node only sums classes listed in status_class_names; a test override of the
        # target (e.g. for another model's class names) should not be silently dropped.
        names = det.setdefault('status_class_names', [])
        names.extend(n for n in args.status_target_class if n not in names)

    # SIGTERM (e.g. from a test script) unwinds like Ctrl-C so the video file is finalized.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)

    lc = lcm.LCM(cfg['lcm_url'])
    node = DetectionNode(lc, cfg)
    video_path = annotate_video_path(cfg, args.annotate_video)
    if video_path:
        from backseat_app.detection.annotator import VideoAnnotator
        fps = args.annotate_fps or det.get('annotate_fps', 10.0)
        # A CLI path is a single file (tests); the config output is split into clips.
        clip_s = None if args.annotate_video else det.get('annotate_clip_s', 60)
        if clip_s and '{utc}' not in video_path:
            root, ext = os.path.splitext(video_path)
            video_path = root + '_{utc}' + (ext or '.mp4')
        node.annotator = VideoAnnotator(video_path, fps, node.status_target_classes, clip_s)
        logger.info("Writing annotated video to %s%s", video_path,
                    " in {:g} s clips".format(clip_s) if clip_s else "")
    try:
        while True:
            lc.handle_timeout(100)
            node.process_pending_images()

            # Periodic status + slate fallback
            if node.publish_status and (time.time() - node.last_quantify_time) >= node.status_interval_s:
                counts, elapsed, frames = node.get_and_reset_counts()
                rates = node.quantify_images(counts, elapsed)
                node.publish_detection_status(frames, counts)
                node.publish_to_slate(rates, frames)
    except KeyboardInterrupt:
        logger.info("Shutting down detection node.")
    finally:
        if node.annotator is not None:
            node.annotator.close()


if __name__ == '__main__':
    main()
