#!/usr/bin/env python3
"""
Reads a video file and republishes its frames as mwt/image_t LCM messages on the
MANTA_LEFT channel — i.e. it stands in for the real camera so the detection node
can be exercised on real footage end-to-end (video -> detection_node -> counts).

Pair it with scripts/run_detection_test.sh, or run it alongside a detection_node
on the same LCM bus and watch PER_CLASS_COUNT (e.g. with tools/lcm_monitor.py).

Test videos are not committed to this repo; by default this looks for *.mp4 in
the sibling triton-detection checkout's test_data/. Override with --video.
"""
import argparse
import glob
import os
import sys
import time

import cv2
import lcm

# This repo keeps the generated LCM types under lcm_types/mwt (also exposed at the
# repo root via the `mwt` bridge symlink). Put lcm_types on the path so `import
# mwt` resolves whether or not PYTHONPATH was set by a wrapper script.
_script_dir = os.path.dirname(os.path.abspath(__file__))
_lcm_types = os.path.abspath(os.path.join(_script_dir, '..', 'lcm_types'))
if _lcm_types not in sys.path:
    sys.path.append(_lcm_types)

try:
    from mwt import image_t
except ImportError:
    print("Error: could not import image_t from mwt (expected under lcm_types/mwt).",
          file=sys.stderr)
    sys.exit(1)

# Where the test clips live by default (sibling checkout, not committed here).
DEFAULT_TEST_DATA = os.path.expanduser('~/software/triton-detection/test_data')


def find_test_video():
    videos = sorted(glob.glob(os.path.join(DEFAULT_TEST_DATA, '*.mp4')))
    if not videos:
        print("No --video given and no .mp4 found in {}.\n"
              "Pass --video /path/to/clip.mp4.".format(DEFAULT_TEST_DATA),
              file=sys.stderr)
        sys.exit(1)
    return videos[0]


def run(video_path, fps, loop, channel, lcm_url):
    lc = lcm.LCM(lcm_url)
    frame_interval = 1.0 / fps
    print("Publishing '{}' -> {} at {} fps{}".format(
        os.path.basename(video_path), channel, fps, " (looping)" if loop else ""),
        flush=True)

    while True:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            print("Error: could not open video: {}".format(video_path), file=sys.stderr)
            sys.exit(1)

        frame_num = 0
        try:
            while True:
                t0 = time.time()
                ret, frame = cap.read()
                if not ret:
                    break

                h, w = frame.shape[:2]
                msg = image_t()
                msg.utime = int(time.time() * 1e6)
                msg.width = w
                msg.height = h
                msg.row_stride = w * 3
                msg.pixelformat = image_t.PIXEL_FORMAT_BGR
                msg.data = frame.tobytes()
                msg.size = len(msg.data)

                lc.publish(channel, msg.encode())
                frame_num += 1

                if frame_num % 100 == 0:
                    print("  published {} frames".format(frame_num), flush=True)

                sleep_time = frame_interval - (time.time() - t0)
                if sleep_time > 0:
                    time.sleep(sleep_time)

        except KeyboardInterrupt:
            print("\nStopped after {} frames.".format(frame_num), flush=True)
            cap.release()
            return
        finally:
            cap.release()

        if not loop:
            print("Done. Published {} frames.".format(frame_num), flush=True)
            return
        print("Looping...", flush=True)


def main():
    p = argparse.ArgumentParser(description="Republish video frames as LCM image_t messages.")
    p.add_argument("--video", default=None,
                   help="path to a video file (default: first .mp4 in {}).".format(DEFAULT_TEST_DATA))
    p.add_argument("--fps", type=float, default=10.0, help="publish rate, frames/sec (default: 10).")
    p.add_argument("--loop", action="store_true", help="loop the video indefinitely.")
    p.add_argument("--channel", default="MANTA_LEFT", help="LCM output channel (default: MANTA_LEFT).")
    p.add_argument("--lcm-url", default="udpm://239.255.76.67:7667?ttl=1", help="LCM URL.")
    args = p.parse_args()

    video_path = args.video or find_test_video()
    if not os.path.isfile(video_path):
        print("Error: video not found: {}".format(video_path), file=sys.stderr)
        sys.exit(1)

    run(video_path, args.fps, args.loop, args.channel, args.lcm_url)


if __name__ == "__main__":
    main()
