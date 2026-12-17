#!/usr/bin/env python3
"""
Quick sanity-check for MANTA_* republisher output.

Subscribes to all MANTA_.* channels, decodes each image_t message, and
verifies that width, height, row_stride, and pixel format match what
camera_config.yaml specifies under manta_republisher.

Run while the republisher is active:
    python3 check_manta_output.py [--config camera_config.yaml] [--timeout 10]
"""

import os
import sys
import lcm
import yaml
import select
import argparse
import threading
from collections import defaultdict


# --- LCM type path setup (same as manta_republisher.py) ---
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for candidate in [
    os.path.join(parent_dir, 'mwt-lcm-types'),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mwt-lcm-types'),
]:
    if os.path.exists(candidate):
        sys.path.insert(0, candidate)
        break

try:
    from mwt import image_t
except ImportError:
    print("ERROR: Could not import image_t from mwt-lcm-types")
    sys.exit(1)


def load_expected(config_path: str) -> dict:
    with open(config_path, 'r') as f:
        raw = yaml.safe_load(f)
    cfg = raw.get('manta_republisher', {})
    return {
        'width':  cfg.get('target_width', 1032),
        'height': cfg.get('target_height', 772),
    }


def main():
    parser = argparse.ArgumentParser(description='Check MANTA_* republisher output dimensions')
    parser.add_argument('--config', default='camera_config.yaml')
    parser.add_argument('--timeout', type=float, default=10.0,
                        help='Seconds to listen before printing summary')
    args = parser.parse_args()

    expected = load_expected(args.config)
    exp_w, exp_h = expected['width'], expected['height']
    exp_stride = exp_w * 3  # RGB = 3 bytes/pixel
    exp_format = image_t.PIXEL_FORMAT_RGB

    print(f"Expected: {exp_w}x{exp_h}, row_stride={exp_stride}, format=PIXEL_FORMAT_RGB")
    print(f"Listening for {args.timeout}s on MANTA_.* ...")
    print()

    # Per-channel tallies: {channel: {'ok': int, 'fail': int, 'errors': [str]}}
    results = defaultdict(lambda: {'ok': 0, 'fail': 0, 'errors': []})
    lock = threading.Lock()

    lc = lcm.LCM("udpm://239.255.76.67:7667?ttl=0")

    def on_message(channel, data):
        try:
            msg = image_t.decode(data)
        except Exception as e:
            with lock:
                results[channel]['fail'] += 1
                results[channel]['errors'].append(f"decode error: {e}")
            return

        issues = []
        if msg.width != exp_w:
            issues.append(f"width {msg.width} != {exp_w}")
        if msg.height != exp_h:
            issues.append(f"height {msg.height} != {exp_h}")
        if msg.row_stride != exp_stride:
            issues.append(f"row_stride {msg.row_stride} != {exp_stride}")
        if msg.pixelformat != exp_format:
            issues.append(f"pixelformat {msg.pixelformat} != {exp_format} (RGB)")
        if msg.size != len(msg.data):
            issues.append(f"size field {msg.size} != actual data len {len(msg.data)}")

        with lock:
            if issues:
                results[channel]['fail'] += 1
                for i in issues:
                    if i not in results[channel]['errors']:
                        results[channel]['errors'].append(i)
            else:
                results[channel]['ok'] += 1

    lc.subscribe("MANTA_.*", on_message)

    # Poll LCM for --timeout seconds
    import time
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        ready = select.select([lc.fileno()], [], [], min(remaining, 0.5))
        if ready[0]:
            lc.handle()

    # --- Summary ---
    print("=" * 55)
    print(f"{'CHANNEL':<25} {'OK':>6} {'FAIL':>6}  ISSUES")
    print("=" * 55)
    if not results:
        print("  No messages received — is the republisher running?")
    else:
        all_passed = True
        for ch in sorted(results):
            r = results[ch]
            status = "PASS" if r['fail'] == 0 else "FAIL"
            if r['fail']:
                all_passed = False
            issues = "; ".join(r['errors']) if r['errors'] else ""
            print(f"  {ch:<23} {r['ok']:>6} {r['fail']:>6}  {issues}")
        print("=" * 55)
        print("Result:", "ALL PASS" if all_passed else "FAILURES DETECTED")


if __name__ == "__main__":
    main()
