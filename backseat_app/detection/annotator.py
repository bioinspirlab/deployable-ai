"""
Boxed-video output for the detection node (test / review aid, off by default).

Each inferred frame is written with its YOLO boxes (classes summed into the slate value in
orange, others in grey) and a panel showing the value most recently published as
_.planktivore_LM_AvgRois, so a video can be checked against what the frontseat received.

With clip_s set the output is split into clips aligned to wall-clock boundaries (e.g. every
minute on the minute); each clip is finalized when the next starts, so an unattended run that
is killed or loses power loses at most the clip in progress.
"""

import logging
import os
import time

import cv2
import numpy as np

TARGET_COLOR = (0, 140, 255)     # BGR orange: classes that feed _.planktivore_LM_AvgRois
OTHER_COLOR = (170, 170, 170)    # BGR grey: everything else the model reports

logger = logging.getLogger(__name__)


class VideoAnnotator:
    def __init__(self, path, fps, target_classes, clip_s=None):
        """path: output file, or with clip_s a template whose '{utc}' is replaced by each
        clip's start time (YYYYmmddTHHMMSSZ)."""
        self.path = path
        self.fps = fps
        self.target_classes = set(target_classes)
        self.clip_s = clip_s if clip_s and clip_s > 0 else None
        self.writer = None
        self._clip = None          # index of the current clip period (clip mode)
        self._size = None

    def _clip_path(self, period):
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(period * self.clip_s))
        return self.path.replace('{utc}', stamp)

    def _open(self, path, w, h):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'mp4v'), self.fps, (w, h))
        if not self.writer.isOpened():
            raise RuntimeError("could not open video writer: {}".format(path))
        self._size = (w, h)
        logger.info("Annotated video: %s", path)

    def _writer_for(self, w, h, now=None):
        if self.clip_s is None:
            if self.writer is None:
                self._open(self.path, w, h)
            return self.writer
        period = int((time.time() if now is None else now) // self.clip_s)
        if self.writer is None or period != self._clip or (w, h) != self._size:
            self.close()
            self._clip = period
            self._open(self._clip_path(period), w, h)
        return self.writer

    def write(self, img_bgr, result, names, counts, status, now=None):
        """
        img_bgr: the frame given to YOLO (BGR, or gray); result: its ultralytics Results (or None);
        counts: per-class counts for this frame; status: dict with the latest slate values
        (avg_rois, frame_count, interval_s, age_s) or None before the first publish.
        """
        frame = cv2.cvtColor(img_bgr, cv2.COLOR_GRAY2BGR) if img_bgr.ndim == 2 else img_bgr.copy()
        h, w = frame.shape[:2]
        writer = self._writer_for(w, h, now)
        scale = max(0.5, h / 1000.0)
        thick = max(1, int(round(2 * scale)))

        if result is not None and result.boxes is not None and len(result.boxes):
            xyxy = result.boxes.xyxy.cpu().numpy().astype(int)
            cls = result.boxes.cls.cpu().numpy().astype(int)
            conf = result.boxes.conf.cpu().numpy()
            for (x0, y0, x1, y1), c, p in zip(xyxy, cls, conf):
                name = names[c]
                color = TARGET_COLOR if name in self.target_classes else OTHER_COLOR
                cv2.rectangle(frame, (x0, y0), (x1, y1), color, thick)
                label = "{} {:.2f}".format(name, p)
                (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, 1)
                ty = y0 - 4 if y0 - th - 6 > 0 else y1 + th + 4
                cv2.rectangle(frame, (x0, ty - th - 3), (x0 + tw + 4, ty + 3), color, -1)
                cv2.putText(frame, label, (x0 + 2, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale,
                            (0, 0, 0), 1, cv2.LINE_AA)

        targets = ', '.join(sorted(self.target_classes)) or '(none)'
        n_target = sum(v for k, v in counts.items() if k in self.target_classes)
        if status is None:
            head = "LM_AvgRois: (not yet published)"
        else:
            head = "LM_AvgRois = {:.2f} count/s   FrameCount = {}".format(
                status['avg_rois'], status['frame_count'])
        lines = [
            (head, (255, 255, 255), 0.8),
            ("  sums: {}   (published every {:.1f} s{})".format(
                targets, status['interval_s'] if status else 0.0,
                ", {:.1f} s ago".format(status['age_s']) if status else ''), (220, 220, 220), 0.5),
            ("this frame: {} target, all: {}".format(
                n_target, ', '.join('{}={}'.format(k, v) for k, v in sorted(counts.items())) or 'none'),
             TARGET_COLOR, 0.55),
        ]
        y = int(10 * scale)
        panel_h = int(sum(30 * s * scale + 8 for _, _, s in lines)) + int(8 * scale)
        overlay = frame.copy()
        cv2.rectangle(overlay, (0, 0), (w, panel_h), (0, 0, 0), -1)
        frame = cv2.addWeighted(overlay, 0.55, frame, 0.45, 0)
        for text, color, s in lines:
            y += int(30 * s * scale)
            cv2.putText(frame, text, (int(10 * scale), y), cv2.FONT_HERSHEY_SIMPLEX, s * scale,
                        color, max(1, int(round(1.5 * s * scale))), cv2.LINE_AA)
            y += 8
        writer.write(np.ascontiguousarray(frame))

    def close(self):
        if self.writer is not None:
            self.writer.release()
            self.writer = None
