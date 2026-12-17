"""
check_sync.py — Camera synchronization analysis and side-by-side visualization.

Usage:
    python check_sync.py --lcm <log.lcmlog> --videos <dir/> --output <dir/>
                         [--gamma 2.2] [--every 30] [--frame N] [--clahe]

What it does:
  1. Reads LCM log, groups frames from all 3 cameras into trigger events,
     prints per-trigger sync stats and startup offset.
  2. Saves side-by-side PNG composites (exposure-corrected) for sampled events.
  3. Optionally extracts frames from the three MP4 videos at a given time offset
     and saves a side-by-side composite.
"""

import sys
import os
import argparse
import subprocess
import glob
import numpy as np

sys.path.insert(0, '/home/ahinduja/.cache/uv/archive-v0/oqB-nOXl40IDO58nPuby9')
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'mwt-lcm-types'))

import cv2
import lcm
from mwt.image_t import image_t

CHANNELS = ['UMANTA_0625C2', 'UMANTA_0625C3', 'UMANTA_067ED4']
CAM_LABELS = {
    'UMANTA_0625C2': 'Cam1 (0625C2)',
    'UMANTA_0625C3': 'Cam2 (0625C3)',
    'UMANTA_067ED4': 'Cam3 (067ED4)',
}
TRIGGER_WINDOW_US = 50_000  # 50ms grouping window


# ── image helpers ────────────────────────────────────────────────────────────

def decode_mjpeg(data: bytes) -> np.ndarray:
    buf = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    return img


def correct_exposure(img: np.ndarray, gamma: float, use_clahe: bool) -> np.ndarray:
    img_f = img.astype(np.float32) / 255.0
    corrected = np.power(img_f, gamma) * 255.0
    corrected = np.clip(corrected, 0, 255).astype(np.uint8)
    if use_clahe:
        lab = cv2.cvtColor(corrected, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        l = clahe.apply(l)
        corrected = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)
    return corrected


def add_label(img: np.ndarray, text_lines: list[str]) -> np.ndarray:
    out = img.copy()
    y = 30
    for line in text_lines:
        cv2.putText(out, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(out, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (255, 255, 255), 1, cv2.LINE_AA)
        y += 28
    return out


def make_composite(images: list[np.ndarray], labels: list[list[str]],
                   scale: float = 0.3) -> np.ndarray:
    panels = []
    for img, lbl in zip(images, labels):
        small = cv2.resize(img, None, fx=scale, fy=scale)
        small = add_label(small, lbl)
        panels.append(small)
    # Pad heights if they differ (shouldn't, but just in case)
    max_h = max(p.shape[0] for p in panels)
    padded = []
    for p in panels:
        if p.shape[0] < max_h:
            pad = np.zeros((max_h - p.shape[0], p.shape[1], 3), dtype=np.uint8)
            p = np.vstack([p, pad])
        padded.append(p)
    return np.hstack(padded)


# ── LCM analysis ─────────────────────────────────────────────────────────────

def load_lcm_frames(log_path: str) -> dict[str, list[tuple[int, bytes]]]:
    """Returns {channel: [(utime_us, jpeg_bytes), ...]} sorted by utime."""
    streams: dict[str, list] = {ch: [] for ch in CHANNELS}
    log = lcm.EventLog(log_path, 'r')
    for event in log:
        if event.channel in CHANNELS:
            msg = image_t.decode(event.data)
            streams[event.channel].append((msg.utime, bytes(msg.data)))
    for ch in CHANNELS:
        streams[ch].sort(key=lambda x: x[0])
    return streams


def group_trigger_events(streams: dict, window_us: int = TRIGGER_WINDOW_US):
    """
    Group frames from all cameras that belong to the same trigger event.
    Returns list of dicts: {channel: (utime, jpeg_bytes)}
    """
    all_events = []
    for ch, frames in streams.items():
        for utime, data in frames:
            all_events.append((utime, ch, data))
    all_events.sort(key=lambda x: x[0])

    groups = []
    current_group: dict = {}
    current_start = None

    for utime, ch, data in all_events:
        if current_start is None or utime - current_start > window_us:
            if current_group:
                groups.append(current_group)
            current_group = {ch: (utime, data)}
            current_start = utime
        else:
            if ch not in current_group:
                current_group[ch] = (utime, data)
    if current_group:
        groups.append(current_group)

    return groups


def print_sync_stats(streams: dict, groups: list):
    print("\n=== LCM Startup Offsets ===")
    first_utimes = {ch: streams[ch][0][0] for ch in CHANNELS if streams[ch]}
    t0 = min(first_utimes.values())
    for ch in CHANNELS:
        offset_ms = (first_utimes[ch] - t0) / 1000.0
        print(f"  {CAM_LABELS[ch]}: first frame offset = {offset_ms:+.1f} ms")

    full_groups = [g for g in groups if len(g) == len(CHANNELS)]
    print(f"\n=== Trigger Group Stats ===")
    print(f"  Total groups: {len(groups)}")
    print(f"  Groups with all {len(CHANNELS)} cameras: {len(full_groups)}")

    if full_groups:
        offsets = []
        for g in full_groups:
            utimes = [g[ch][0] for ch in CHANNELS if ch in g]
            offsets.append((max(utimes) - min(utimes)) / 1000.0)
        offsets = np.array(offsets)
        print(f"  Within-trigger spread: mean={offsets.mean():.2f}ms  "
              f"max={offsets.max():.2f}ms  std={offsets.std():.2f}ms")

    print(f"\n=== Per-Camera Frame Counts ===")
    for ch in CHANNELS:
        n = len(streams[ch])
        if n >= 2:
            span = (streams[ch][-1][0] - streams[ch][0][0]) / 1e6
            print(f"  {CAM_LABELS[ch]}: {n} frames over {span:.1f}s")


# ── video frame extraction ───────────────────────────────────────────────────

def extract_video_frame(video_path: str, time_s: float, out_path: str):
    cmd = [
        'ffmpeg', '-y', '-ss', str(time_s),
        '-i', video_path,
        '-vframes', '1',
        '-q:v', '2',
        out_path
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_video_composite(video_dir: str, time_s: float, output_path: str,
                         gamma: float, use_clahe: bool):
    mp4s = sorted(glob.glob(os.path.join(video_dir, '*.mp4')))
    if len(mp4s) != 3:
        print(f"  Expected 3 MP4 files in {video_dir}, found {len(mp4s)}")
        return

    images, labels = [], []
    for mp4 in mp4s:
        name = os.path.basename(mp4)
        tmp = f'/tmp/_check_sync_{name}.jpg'
        extract_video_frame(mp4, time_s, tmp)
        if not os.path.exists(tmp):
            print(f"  Failed to extract frame from {name}")
            continue
        img = cv2.imread(tmp)
        img = correct_exposure(img, gamma, use_clahe)
        images.append(img)
        labels.append([name.split('_Cam')[1][:8], f'T={time_s:.1f}s'])

    if len(images) == 3:
        composite = make_composite(images, labels, scale=0.3)
        cv2.imwrite(output_path, composite)
        print(f"  Saved video composite → {output_path}")


# ── main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description='Camera sync check & visualization')
    parser.add_argument('--lcm', required=True, help='Path to .lcmlog file')
    parser.add_argument('--videos', default=None, help='Directory containing 3 MP4 files')
    parser.add_argument('--output', default='output', help='Output directory for PNGs')
    parser.add_argument('--gamma', type=float, default=2.2,
                        help='Gamma correction (>1 = darken overexposed, default 2.2)')
    parser.add_argument('--clahe', action='store_true',
                        help='Also apply CLAHE for local contrast enhancement')
    parser.add_argument('--every', type=int, default=30,
                        help='Save every N-th trigger event composite (default 30)')
    parser.add_argument('--frame', type=int, default=None,
                        help='Also save this specific trigger group index as "frame_N.png"')
    parser.add_argument('--video-time', type=float, default=None,
                        help='Extract video frames at this time offset (seconds)')
    parser.add_argument('--scale', type=float, default=0.3,
                        help='Scale factor for output images (default 0.3)')
    args = parser.parse_args()

    os.makedirs(args.output, exist_ok=True)

    print(f"Loading LCM log: {args.lcm}")
    streams = load_lcm_frames(args.lcm)
    groups = group_trigger_events(streams)
    print_sync_stats(streams, groups)

    full_groups = [g for g in groups if len(g) == len(CHANNELS)]

    print(f"\n=== Saving LCM composites (every {args.every} trigger events) ===")
    saved = 0
    for i, g in enumerate(full_groups):
        save_this = (i % args.every == 0) or (i == args.frame)
        if not save_this:
            continue

        images, labels = [], []
        ref_utime = min(g[ch][0] for ch in CHANNELS if ch in g)

        for ch in CHANNELS:
            if ch not in g:
                continue
            utime, jpeg_bytes = g[ch]
            img = decode_mjpeg(jpeg_bytes)
            if img is None:
                print(f"  Warning: failed to decode frame for {ch} at group {i}")
                continue
            img = correct_exposure(img, args.gamma, args.clahe)
            offset_ms = (utime - ref_utime) / 1000.0
            label = CAM_LABELS[ch]
            labels.append([label, f'utime={utime}', f'offset={offset_ms:+.1f}ms'])
            images.append(img)

        if len(images) == 3:
            fname = f'sync_{i:04d}.png'
            if i == args.frame:
                fname = f'frame_{i:04d}.png'
            out_path = os.path.join(args.output, fname)
            composite = make_composite(images, labels, scale=args.scale)
            cv2.imwrite(out_path, composite)
            print(f"  [{i:04d}] saved → {out_path}")
            saved += 1

    print(f"\nSaved {saved} LCM composite(s) to {args.output}/")

    if args.videos and args.video_time is not None:
        print(f"\n=== Extracting video frames at T={args.video_time}s ===")
        out_path = os.path.join(args.output, f'video_T{args.video_time:.1f}s.png')
        make_video_composite(args.videos, args.video_time, out_path,
                             args.gamma, args.clahe)

    print("\nDone.")


if __name__ == '__main__':
    main()
