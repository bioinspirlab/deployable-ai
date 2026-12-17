#!/usr/bin/env python3
"""
Camera Sync Simulator

Verifies that the timestamp-based PTS fix produces correctly aligned MP4 files
from three simulated cameras with intentional startup offsets.

Bypasses VmbPy entirely by injecting (pixels, timestamp) tuples directly into
GStreamerVideoStreamer.frame_queues, then runs the real GStreamer pipeline,
and uses ffprobe to measure per-camera first-frame PTS.

Usage:
    cd /home/dsbi/software/bioinsp-triton-cam
    python3 triton/tools/camera_sync_simulator.py
"""

import sys
import time
import queue
import threading
import subprocess
import tempfile
import logging
from pathlib import Path
from typing import List, Optional
from unittest.mock import MagicMock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gstreamer import GStreamerVideoStreamer

# ── Simulation parameters ──────────────────────────────────────────────────────

NUM_CAMERAS = 3
FPS = 15
RECORD_DURATION_S = 5.0
RESOLUTION = (320, 240)  # small frames → fast encoding

# Camera startup offsets: cam_0 is the reference, cam_1 and cam_2 arrive late
# (simulates sequential hardware startup or missed first trigger)
STARTUP_OFFSETS_S = [0.0, 1 / FPS, 2 / FPS]   # 0ms, ~67ms, ~133ms at 15fps

# Solid BGR colours per camera for easy visual identification
FRAME_COLORS_BGR = [
    (255, 50, 50),   # cam_0: blue-ish
    (50, 255, 50),   # cam_1: green-ish
    (50, 50, 255),   # cam_2: red-ish
]

# ── Mock infrastructure ────────────────────────────────────────────────────────

def _make_cam_info(index: int) -> MagicMock:
    cam = MagicMock()
    cam.camera_id = f"sim_cam_{index}"
    cam.display_name = f"SimCam{index}"
    cam.settings.width = RESOLUTION[0]
    cam.settings.height = RESOLUTION[1]
    cam.settings.frame_rate = float(FPS)
    return cam


def _make_config_manager(out_dir: Path) -> MagicMock:
    cfg = MagicMock()
    cfg.config = {
        'video_streaming': {
            'enabled': True,
            'codec': 'h264',
            'hardware_preset': 'fast',
            'bitrate': 500_000,
            'gop_size': FPS,
            'record_to_file': True,
            'file_location': str(out_dir),
            'file_prefix': 'sim',
            'use_nvmm': False,         # software x264enc — runs on any machine
            'rtsp_enabled': False,
            'segment_enabled': False,  # one file per camera for simple analysis
            'cameras': 'all',
        }
    }
    cfg.has_deployment_config.return_value = False
    cfg.get_system_config.return_value = {'log_level': 'WARNING'}
    return cfg


def _make_camera_manager(cameras: list) -> MagicMock:
    mgr = MagicMock()
    mgr.get_all_cameras.return_value = cameras
    mgr.get_camera_count.return_value = len(cameras)
    return mgr


# ── Frame injection ────────────────────────────────────────────────────────────

def _inject_frames(
    streamer: GStreamerVideoStreamer,
    camera_id: str,
    color_bgr: tuple,
    startup_offset_s: float,
    base_time: float,
    stop_event: threading.Event,
) -> None:
    """
    Sleep startup_offset_s then push (pixels, timestamp) tuples at real FPS pace.
    base_time is the shared reference wall-clock so all cameras share the same epoch.
    """
    time.sleep(startup_offset_s)

    frame = np.full((RESOLUTION[1], RESOLUTION[0], 3), color_bgr, dtype=np.uint8)
    frame_interval = 1.0 / FPS
    deadline = base_time + startup_offset_s  # ideal time for first frame

    while not stop_event.is_set():
        ts = deadline
        deadline += frame_interval

        try:
            streamer.frame_queues[camera_id].put((frame.copy(), ts), timeout=2.0)
        except queue.Full:
            pass  # feeder is behind; drop this frame

        # Pace injection to real FPS so the queue doesn't flood
        sleep_s = deadline - time.time()
        if sleep_s > 0:
            time.sleep(sleep_s)


# ── ffprobe analysis ───────────────────────────────────────────────────────────

def _first_frame_pts_s(mp4_path: Path) -> Optional[float]:
    """Return the pts_time (seconds) of the first video frame, or None on error."""
    cmd = [
        'ffprobe', '-v', 'quiet',
        '-select_streams', 'v:0',
        '-show_entries', 'packet=pts_time',
        '-of', 'csv=p=0',
        str(mp4_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
        return float(lines[0]) if lines else None
    except Exception as exc:
        print(f"  ffprobe error for {mp4_path.name}: {exc}")
        return None


def _frame_count(mp4_path: Path) -> int:
    """Return number of video frames in the file."""
    cmd = [
        'ffprobe', '-v', 'quiet',
        '-select_streams', 'v:0',
        '-count_packets',
        '-show_entries', 'stream=nb_read_packets',
        '-of', 'csv=p=0',
        str(mp4_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        val = result.stdout.strip()
        return int(val) if val.isdigit() else 0
    except Exception:
        return 0


def _analyze_and_report(out_dir: Path) -> bool:
    mp4_files = sorted(out_dir.glob("*.mp4"))
    if len(mp4_files) < NUM_CAMERAS:
        print(f"\nERROR: Expected {NUM_CAMERAS} MP4 files, found {len(mp4_files)} in {out_dir}")
        for f in mp4_files:
            print(f"  {f.name}")
        return False

    print(f"\nOutput files: {out_dir}")
    frame_period_s = 1.0 / FPS

    pts_values: List[Optional[float]] = []
    for i, mp4 in enumerate(mp4_files[:NUM_CAMERAS]):
        pts = _first_frame_pts_s(mp4)
        n = _frame_count(mp4)
        pts_values.append(pts)
        pts_str = f"{pts * 1000:.2f} ms" if pts is not None else "N/A"
        print(f"  cam_{i} ({mp4.name}): first PTS = {pts_str}, frames = {n}")

    if any(p is None for p in pts_values):
        print("\nERROR: Could not read PTS from one or more files.")
        return False

    # With a shared epoch, cam_0 gets PTS≈0 and each later camera gets PTS≈startup_offset.
    # This verifies that cross-camera startup delays are preserved in the PTS values.
    print("\n--- Timing report ---")
    print(f"Tolerance: ±{frame_period_s * 1000:.1f} ms (one frame period)")

    all_pass = True
    for i, pts in enumerate(pts_values[:NUM_CAMERAS]):
        expected_ms = STARTUP_OFFSETS_S[i] * 1000
        actual_ms = pts * 1000
        diff_ms = abs(actual_ms - expected_ms)
        status = "PASS" if diff_ms < frame_period_s * 1000 else "FAIL"
        if status == "FAIL":
            all_pass = False
        print(f"  cam_{i}: first PTS = {actual_ms:.2f} ms "
              f"(expected ≈ {expected_ms:.1f} ms), diff = {diff_ms:.2f} ms [{status}]")

    print(f"\nOverall: {'PASS ✓' if all_pass else 'FAIL ✗'}")
    if all_pass:
        print("Shared epoch verified: cross-camera startup offsets are preserved in PTS.")
    return all_pass


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> int:
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s: %(message)s')

    out_dir = Path(tempfile.mkdtemp(prefix="cam_sync_sim_"))
    print(f"Camera Sync Simulator")
    print(f"  Cameras: {NUM_CAMERAS}, FPS: {FPS}, Duration: {RECORD_DURATION_S}s")
    print(f"  Startup offsets: {[f'{o*1000:.1f}ms' for o in STARTUP_OFFSETS_S]}")
    print(f"  Output: {out_dir}")
    print()

    cameras = [_make_cam_info(i) for i in range(NUM_CAMERAS)]
    config_manager = _make_config_manager(out_dir)
    camera_manager = _make_camera_manager(cameras)

    print("Initializing GStreamer pipeline...")
    streamer = GStreamerVideoStreamer(config_manager, camera_manager)

    if not streamer.initialize_video_system():
        print("ERROR: initialize_video_system() failed")
        return 1

    if not streamer.start_video_streaming():
        print("ERROR: start_video_streaming() failed")
        return 1

    # Give pipelines a moment to reach PLAYING state
    time.sleep(1.0)

    print(f"Injecting {int(RECORD_DURATION_S * FPS)} frames per camera...")
    stop_event = threading.Event()
    base_time = time.time()

    threads = []
    for i, cam in enumerate(cameras):
        t = threading.Thread(
            target=_inject_frames,
            args=(streamer, cam.camera_id, FRAME_COLORS_BGR[i],
                  STARTUP_OFFSETS_S[i], base_time, stop_event),
            daemon=True,
            name=f"Injector-{i}",
        )
        threads.append(t)

    for t in threads:
        t.start()

    time.sleep(RECORD_DURATION_S + max(STARTUP_OFFSETS_S) + 0.5)
    stop_event.set()

    for t in threads:
        t.join(timeout=3.0)

    print("Draining queues and sending EOS...")

    # Wait for each feeder queue to drain (frames already injected, just need processing)
    deadline = time.time() + 10.0
    while time.time() < deadline:
        all_empty = all(q.empty() for q in streamer.frame_queues.values())
        if all_empty:
            break
        time.sleep(0.1)

    # Send EOS directly to each appsrc — triggers mp4mux to finalize the file
    from gi.repository import Gst
    for camera_id, appsrc in list(streamer.appsrcs.items()):
        try:
            appsrc.emit("end-of-stream")
            print(f"  EOS sent to {camera_id}")
        except Exception as exc:
            print(f"  EOS error for {camera_id}: {exc}")

    # Give mp4mux time to write the MOOV atom and close the file
    print("Waiting for mp4mux to finalize files (8s)...")
    time.sleep(8.0)

    # Stop pipelines with a hard timeout — do NOT call request_external_shutdown()
    # which blocks on _validate_video_files() and complex machinery
    print("Stopping pipelines...")
    streamer.is_streaming = False
    streamer.stop_event.set()
    streamer.external_shutdown_requested = True

    for pipeline_id, pipeline in list(streamer.pipelines.items()):
        try:
            pipeline.set_state(Gst.State.NULL)
            pipeline.get_state(3 * Gst.SECOND)
        except Exception:
            pass

    if streamer.main_loop and streamer.main_loop.is_running():
        streamer.main_loop.quit()

    ok = _analyze_and_report(out_dir)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
