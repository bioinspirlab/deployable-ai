#!/usr/bin/env python3
"""
Video Timing Analyzer

Extracts PTS values from recorded MP4 files and reports:
  - Inter-frame interval statistics (mean, std dev, min, max)
  - Missed trigger detection (intervals > 1.5× expected)
  - Cross-camera first-frame PTS offset within each session

Groups files by recording session (cameras that started within 60s of each other).

Usage:
    python3 triton/tools/analyze_video_timing.py <recordings_dir> [--fps N] [--segment N]
"""

import sys
import re
import subprocess
import argparse
from pathlib import Path
from datetime import datetime, timezone
from collections import defaultdict
from typing import List, Optional, Dict, Tuple

import numpy as np


# ── ffprobe helpers ───────────────────────────────────────────────────────────

def get_pts_values(mp4_path: Path, max_frames: int = 0) -> Optional[np.ndarray]:
    """Return array of PTS values in seconds for every video frame."""
    cmd = [
        'ffprobe', '-v', 'quiet',
        '-select_streams', 'v:0',
        '-show_entries', 'packet=pts_time',
        '-of', 'csv=p=0',
        str(mp4_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        if not lines:
            return None
        pts = np.array([float(l) for l in lines])
        if max_frames > 0:
            pts = pts[:max_frames]
        return pts
    except Exception as exc:
        print(f"    ffprobe error: {exc}")
        return None


def get_video_info(mp4_path: Path) -> dict:
    """Return basic video stream info (fps, frame count, duration)."""
    cmd = [
        'ffprobe', '-v', 'quiet',
        '-select_streams', 'v:0',
        '-show_entries', 'stream=r_frame_rate,nb_frames,duration',
        '-of', 'csv=p=0',
        str(mp4_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        parts = result.stdout.strip().split(',')
        fps_str = parts[0] if len(parts) > 0 else '0/1'
        num, den = fps_str.split('/') if '/' in fps_str else (fps_str, '1')
        fps = float(num) / float(den) if float(den) != 0 else 0
        nb_frames = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        duration = float(parts[2]) if len(parts) > 2 else 0
        return {'fps': fps, 'nb_frames': nb_frames, 'duration': duration}
    except Exception:
        return {'fps': 0, 'nb_frames': 0, 'duration': 0}


# ── Filename parsing ──────────────────────────────────────────────────────────

# e.g. Triton53_20260428T144709Z_Cam1_05A427_00000.mp4
FILENAME_RE = re.compile(
    r'^(?P<prefix>.+?)_'
    r'(?P<ts>\d{8}T\d{6}Z)_'
    r'(?P<cam>.+)_'
    r'(?P<seg>\d+)\.mp4$'
)

def parse_filename(path: Path) -> Optional[dict]:
    m = FILENAME_RE.match(path.name)
    if not m:
        return None
    ts = datetime.strptime(m.group('ts'), '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
    return {
        'path': path,
        'prefix': m.group('prefix'),
        'ts': ts,
        'cam': m.group('cam'),
        'seg': int(m.group('seg')),
    }


# ── Session grouping ──────────────────────────────────────────────────────────

def group_into_sessions(files: List[dict], gap_s: int = 120) -> List[List[dict]]:
    """
    Group parsed files into recording sessions. Files within `gap_s` seconds
    of the earliest file in a group belong to the same session.
    One session = one trigger of the recording system (N cameras, M segments each).
    """
    if not files:
        return []

    # Sort by camera-start timestamp
    by_cam_ts = defaultdict(list)
    for f in files:
        by_cam_ts[(f['cam'], f['seg'])].append(f)

    # Determine unique session anchors: the earliest timestamp per camera per session
    # Strategy: cluster camera-start times within gap_s seconds
    cam_starts = sorted({f['ts'] for f in files if f['seg'] == 0})

    sessions: List[List[dict]] = []
    used: set = set()
    for anchor in cam_starts:
        if anchor in used:
            continue
        # All files whose camera-start time is within gap_s of this anchor
        session_files = [
            f for f in files
            if abs((f['ts'] - anchor).total_seconds()) <= gap_s
            and f['ts'] not in used
        ]
        if session_files:
            sessions.append(session_files)
            for f in session_files:
                used.add(f['ts'])

    return sessions


# ── Per-file analysis ─────────────────────────────────────────────────────────

def analyze_file(info: dict, expected_fps: float, max_frames: int = 500) -> Optional[dict]:
    path = info['path']
    pts = get_pts_values(path, max_frames=max_frames)
    if pts is None or len(pts) < 2:
        return None

    intervals = np.diff(pts)
    expected_interval = 1.0 / expected_fps if expected_fps > 0 else None

    missed = 0
    if expected_interval:
        missed = int(np.sum(intervals > 1.5 * expected_interval))

    return {
        'path': path,
        'cam': info['cam'],
        'seg': info['seg'],
        'first_pts': pts[0],
        'last_pts': pts[-1],
        'n_frames': len(pts),
        'interval_mean': float(np.mean(intervals)),
        'interval_std': float(np.std(intervals)),
        'interval_min': float(np.min(intervals)),
        'interval_max': float(np.max(intervals)),
        'missed_triggers': missed,
        'intervals': intervals,
    }


# ── Reporting ─────────────────────────────────────────────────────────────────

def fmt_ms(s: float) -> str:
    return f"{s * 1000:.2f} ms"


def report_session(session_files: List[dict], expected_fps: float,
                   segment: Optional[int], max_frames: int) -> None:
    # Pick which segment to show
    cams = sorted({f['cam'] for f in session_files})
    session_ts = min(f['ts'] for f in session_files)
    print(f"\n{'═'*70}")
    print(f"Session: {session_ts.strftime('%Y-%m-%d %H:%M:%S UTC')}  "
          f"({len(cams)} cameras)")
    print(f"{'═'*70}")

    results = []
    for cam in cams:
        cam_files = sorted([f for f in session_files if f['cam'] == cam],
                           key=lambda x: x['seg'])
        if not cam_files:
            continue

        if segment is not None:
            segs = [f for f in cam_files if f['seg'] == segment]
            target = segs[0] if segs else cam_files[0]
        else:
            target = cam_files[0]  # first segment by default

        r = analyze_file(target, expected_fps, max_frames)
        if r:
            results.append(r)

    if not results:
        print("  (no analyzable files)")
        return

    # Cross-camera first-frame offset
    first_pts_vals = [r['first_pts'] for r in results]
    min_pts = min(first_pts_vals)

    print(f"\n  {'Camera':<25} {'Seg':>4}  {'Frames':>7}  {'First PTS':>12}  "
          f"{'Mean IFI':>10}  {'Std IFI':>9}  {'Max IFI':>9}  {'Missed':>7}")
    print(f"  {'-'*25}  {'-'*4}  {'-'*7}  {'-'*12}  {'-'*10}  {'-'*9}  {'-'*9}  {'-'*7}")

    for r in results:
        offset = r['first_pts'] - min_pts
        print(f"  {r['cam']:<25} {r['seg']:>4}  {r['n_frames']:>7}  "
              f"{fmt_ms(r['first_pts']):>12}  "
              f"{fmt_ms(r['interval_mean']):>10}  "
              f"{fmt_ms(r['interval_std']):>9}  "
              f"{fmt_ms(r['interval_max']):>9}  "
              f"{r['missed_triggers']:>7}")

    # Cross-camera PTS spread
    spread_ms = (max(first_pts_vals) - min(first_pts_vals)) * 1000
    expected_ifi_ms = 1000.0 / expected_fps if expected_fps > 0 else 0
    print(f"\n  Cross-camera first-PTS spread: {spread_ms:.2f} ms  "
          f"(expected IFI: {expected_ifi_ms:.1f} ms)")

    if expected_fps > 0:
        uniform = all(r['interval_std'] * 1000 < 0.1 for r in results)
        if uniform:
            print("  ⚠ Inter-frame intervals are perfectly uniform → synthetic PTS (pre-fix)")
        else:
            print("  ✓ Inter-frame intervals show real timing variation → timestamp-based PTS (post-fix)")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('recordings_dir', help='Directory containing MP4 files')
    ap.add_argument('--fps', type=float, default=0,
                    help='Expected trigger FPS (auto-detected if omitted)')
    ap.add_argument('--segment', type=int, default=None,
                    help='Which segment number to analyze per camera (default: 0)')
    ap.add_argument('--max-frames', type=int, default=300,
                    help='Max frames to read per file (default: 300)')
    ap.add_argument('--session', type=str, default=None,
                    help='Analyze only sessions matching this date/time substring')
    args = ap.parse_args()

    recordings_dir = Path(args.recordings_dir)
    if not recordings_dir.exists():
        print(f"ERROR: {recordings_dir} does not exist")
        sys.exit(1)

    # Parse all MP4 filenames
    all_files = []
    for path in sorted(recordings_dir.glob('*.mp4')):
        info = parse_filename(path)
        if info:
            all_files.append(info)

    if not all_files:
        print(f"No recognized MP4 files in {recordings_dir}")
        sys.exit(1)

    print(f"Found {len(all_files)} files across "
          f"{len({f['cam'] for f in all_files})} cameras")

    # Group into sessions
    sessions = group_into_sessions(all_files)
    print(f"Detected {len(sessions)} recording sessions")

    # Filter by session substring if requested
    if args.session:
        sessions = [s for s in sessions
                    if args.session in min(f['ts'] for f in s).strftime('%Y%m%dT%H%M%SZ')]
        print(f"Filtered to {len(sessions)} sessions matching '{args.session}'")

    # Auto-detect FPS from first file if not provided
    expected_fps = args.fps
    if expected_fps == 0 and all_files:
        info = get_video_info(all_files[0]['path'])
        expected_fps = info['fps']
        if expected_fps > 0:
            print(f"Auto-detected FPS: {expected_fps:.1f}")

    for session in sessions:
        report_session(session, expected_fps, args.segment, args.max_frames)

    print()


if __name__ == '__main__':
    main()
