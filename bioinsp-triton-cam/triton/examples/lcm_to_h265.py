"""
lcm_to_h265.py — Convert LCM image log to H.265 MP4 videos, one per camera.

Frames are already stored as MJPEG in the LCM log. This script extracts them
with their actual capture timestamps (utime) and encodes to H.265 using ffmpeg,
preserving the real inter-frame timing so the resulting videos can be compared
directly against the originals for quality and synchronisation.

Usage:
    python lcm_to_h265.py --lcm <log.lcmlog> --output <dir/>
                          [--crf 28] [--preset medium] [--channels C1 C2 C3]
"""

import sys
import os
import argparse
import subprocess
import tempfile
import shutil

sys.path.insert(0, '/home/ahinduja/.cache/uv/archive-v0/oqB-nOXl40IDO58nPuby9')
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'mwt-lcm-types'))

import lcm
from mwt.image_t import image_t

CHANNELS = {
    'UMANTA_0625C2': 'Cam1_0625C2',
    'UMANTA_0625C3': 'Cam2_0625C3',
    'UMANTA_067ED4': 'Cam3_067ED4',
}


def load_frames(log_path: str, channels: list[str]) -> dict[str, list[tuple[int, bytes]]]:
    """Read LCM log, return {channel: [(utime_us, jpeg_bytes), ...]} sorted by utime."""
    streams: dict[str, list] = {ch: [] for ch in channels}
    log = lcm.EventLog(log_path, 'r')
    for event in log:
        if event.channel in streams:
            msg = image_t.decode(event.data)
            streams[event.channel].append((msg.utime, bytes(msg.data)))
    for ch in channels:
        streams[ch].sort(key=lambda x: x[0])
    return streams


def write_video(frames: list[tuple[int, bytes]], output_path: str,
                label: str, crf: int, preset: str) -> dict:
    """
    Write a list of (utime_us, jpeg_bytes) frames to an H.265 MP4.

    Uses ffmpeg concat demuxer so each frame's real duration (from utime diff)
    is embedded as PTS — same way the investigation fix would work.
    """
    if not frames:
        print(f"  [{label}] No frames, skipping.")
        return {}

    tmpdir = tempfile.mkdtemp(prefix=f'lcm_h265_{label}_')
    try:
        print(f"  [{label}] Writing {len(frames)} JPEG frames to temp dir...")

        # Write raw JPEG bytes — no re-encoding, original quality preserved
        for i, (utime, jpeg_bytes) in enumerate(frames):
            jpg_path = os.path.join(tmpdir, f'{i:06d}.jpg')
            with open(jpg_path, 'wb') as f:
                f.write(jpeg_bytes)

        # Build ffmpeg concat manifest with real frame durations from utime
        manifest_path = os.path.join(tmpdir, 'manifest.txt')
        with open(manifest_path, 'w') as f:
            f.write('ffconcat version 1.0\n')
            for i, (utime, _) in enumerate(frames):
                jpg_name = f'{i:06d}.jpg'
                if i < len(frames) - 1:
                    duration_s = (frames[i + 1][0] - utime) / 1e6
                else:
                    # Last frame: use same duration as the previous interval
                    duration_s = (frames[-1][0] - frames[-2][0]) / 1e6 if len(frames) > 1 else 0.1
                f.write(f'file {jpg_name!r}\n')
                f.write(f'duration {duration_s:.6f}\n')

        # Encode with libx265, preserving variable frame rate from concat manifest
        cmd = [
            'ffmpeg', '-y',
            '-f', 'concat', '-safe', '0', '-i', manifest_path,
            '-c:v', 'libx265',
            '-crf', str(crf),
            '-preset', preset,
            '-fps_mode', 'vfr',      # honour per-frame durations, no frame duplication
            '-tag:v', 'hvc1',        # playable in more players
            '-movflags', '+faststart',
            output_path
        ]
        print(f"  [{label}] Encoding H.265 → {output_path}")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"  [{label}] ffmpeg error:\n{result.stderr[-1000:]}")
            return {}

        # Gather stats
        span_s = (frames[-1][0] - frames[0][0]) / 1e6
        size_mb = os.path.getsize(output_path) / 1e6
        print(f"  [{label}] Done: {len(frames)} frames, {span_s:.2f}s, {size_mb:.1f} MB")
        return {
            'frames': len(frames),
            'span_s': span_s,
            'size_mb': size_mb,
            'first_utime': frames[0][0],
            'last_utime': frames[-1][0],
        }

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def print_comparison_table(stats: dict[str, dict]):
    print("\n=== Output Summary ===")
    for label, s in stats.items():
        if s:
            print(f"  {label}: {s['frames']} frames, {s['span_s']:.2f}s, {s['size_mb']:.1f} MB")

    utimes = {label: s['first_utime'] for label, s in stats.items() if s}
    if len(utimes) > 1:
        t0 = min(utimes.values())
        print("\n=== First-frame utime offsets (startup stagger) ===")
        for label, ut in utimes.items():
            print(f"  {label}: {(ut - t0)/1000:.1f} ms")


def main():
    parser = argparse.ArgumentParser(description='Convert LCM image log to H.265 MP4s')
    parser.add_argument('--lcm', required=True, help='Path to .lcmlog file')
    parser.add_argument('--output', default='cam-temp/output', help='Output directory')
    parser.add_argument('--crf', type=int, default=28,
                        help='H.265 CRF quality (lower = better, default 28)')
    parser.add_argument('--preset', default='medium',
                        help='libx265 preset (ultrafast/medium/slow, default medium)')
    parser.add_argument('--channels', nargs='+', default=list(CHANNELS.keys()),
                        help='LCM channels to convert (default: all 3 cameras)')
    args = parser.parse_args()

    os.makedirs(args.output, exist_ok=True)

    log_stem = os.path.splitext(os.path.basename(args.lcm))[0]

    print(f"Loading LCM log: {args.lcm}")
    streams = load_frames(args.lcm, args.channels)

    stats = {}
    for ch in args.channels:
        frames = streams.get(ch, [])
        cam_label = CHANNELS.get(ch, ch)
        out_name = f'{log_stem}_{cam_label}_lcm.mp4'
        out_path = os.path.join(args.output, out_name)
        print(f"\n[{cam_label}] {len(frames)} frames")
        s = write_video(frames, out_path, cam_label, args.crf, args.preset)
        stats[cam_label] = s

    print_comparison_table(stats)
    print(f"\nOutput files in: {args.output}")
    print("Compare with originals using:")
    print("  ffprobe -v quiet -show_streams -print_format json <file.mp4>")


if __name__ == '__main__':
    main()
