#!/usr/bin/env python3
"""
LCM message size benchmark tool for A/B testing raw vs MJPEG publishing.

Subscribes to UMANTA_* channels and reports per-channel and aggregate
message size statistics. Runs for a fixed duration then prints a summary.

Usage:
  # Run with raw publishing (publish_mjpeg: false in config):
  python3 lcm_size_benchmark.py --duration 30

  # Flip publish_mjpeg: true in camera_config.yaml, then:
  python3 lcm_size_benchmark.py --duration 30

  # Or watch live with shorter window:
  python3 lcm_size_benchmark.py --duration 60 --interval 5
"""

import os
import sys
import time
import argparse
import threading
from collections import defaultdict

# Resolve mwt-lcm-types path
_here = os.path.dirname(os.path.abspath(__file__))
_root = os.path.dirname(_here)
for candidate in [os.path.join(_root, 'mwt-lcm-types'),
                  os.path.join(_here, '..', 'mwt-lcm-types')]:
    if os.path.exists(candidate):
        sys.path.insert(0, candidate)
        break

try:
    import lcm
    from mwt import image_t
except ImportError as e:
    print(f"ERROR: {e}")
    print("Make sure lcm and mwt-lcm-types are installed.")
    sys.exit(1)

FORMAT_NAMES = {
    image_t.PIXEL_FORMAT_MJPEG: "MJPEG",
    image_t.PIXEL_FORMAT_BGR:   "BGR",
    image_t.PIXEL_FORMAT_RGB:   "RGB",
    image_t.PIXEL_FORMAT_GRAY:  "GRAY",
    image_t.PIXEL_FORMAT_BAYER_RGGB: "BAYER_RGGB",
    image_t.PIXEL_FORMAT_BAYER_GBRG: "BAYER_GBRG",
    image_t.PIXEL_FORMAT_BAYER_GRBG: "BAYER_GRBG",
    image_t.PIXEL_FORMAT_BAYER_BGGR: "BAYER_BGGR",
}

BYTES_PER_PIXEL = {
    image_t.PIXEL_FORMAT_MJPEG:      None,  # variable
    image_t.PIXEL_FORMAT_BGR:        3,
    image_t.PIXEL_FORMAT_RGB:        3,
    image_t.PIXEL_FORMAT_GRAY:       1,
    image_t.PIXEL_FORMAT_BAYER_RGGB: 1,
    image_t.PIXEL_FORMAT_BAYER_GBRG: 1,
    image_t.PIXEL_FORMAT_BAYER_GRBG: 1,
    image_t.PIXEL_FORMAT_BAYER_BGGR: 1,
}


class ChannelStats:
    def __init__(self):
        self.lock = threading.Lock()
        self.msg_count = 0
        self.total_bytes = 0
        self.total_uncompressed_bytes = 0
        self.min_bytes = float('inf')
        self.max_bytes = 0
        self.pixel_formats = defaultdict(int)
        self.last_utime = None
        self.width = 0
        self.height = 0
        # window tracking for live rate
        self._window_start = time.time()
        self._window_bytes = 0
        self._window_msgs = 0
        self.rate_mbps = 0.0
        self.fps = 0.0

    def record(self, msg_bytes: int, uncompressed_bytes: int, pixel_format: int,
               utime: int, width: int, height: int):
        with self.lock:
            self.msg_count += 1
            self.total_bytes += msg_bytes
            self.total_uncompressed_bytes += uncompressed_bytes
            self.min_bytes = min(self.min_bytes, msg_bytes)
            self.max_bytes = max(self.max_bytes, msg_bytes)
            self.pixel_formats[pixel_format] += 1
            self.last_utime = utime
            self.width = width
            self.height = height
            self._window_bytes += msg_bytes
            self._window_msgs += 1

    def tick_window(self):
        """Called periodically to update rate estimates."""
        with self.lock:
            now = time.time()
            elapsed = now - self._window_start
            if elapsed > 0:
                self.rate_mbps = self._window_bytes / elapsed / 1e6
                self.fps = self._window_msgs / elapsed
            self._window_start = now
            self._window_bytes = 0
            self._window_msgs = 0

    @property
    def avg_bytes(self):
        return self.total_bytes / self.msg_count if self.msg_count else 0

    @property
    def compression_ratio(self):
        if self.total_bytes > 0 and self.total_uncompressed_bytes > 0:
            return self.total_uncompressed_bytes / self.total_bytes
        return 1.0

    @property
    def dominant_format(self):
        if not self.pixel_formats:
            return "unknown"
        fmt = max(self.pixel_formats, key=self.pixel_formats.get)
        return FORMAT_NAMES.get(fmt, f"fmt_{fmt}")


class LCMSizeBenchmark:
    def __init__(self, lcm_url: str, duration: int, interval: float):
        self.lcm_url = lcm_url
        self.duration = duration
        self.interval = interval
        self.channel_stats: dict[str, ChannelStats] = defaultdict(ChannelStats)
        self.lock = threading.Lock()
        self.start_time = None
        self.stop_event = threading.Event()

    def _on_message(self, channel: str, data: bytes):
        try:
            msg = image_t.decode(data)
        except Exception:
            return

        bpp = BYTES_PER_PIXEL.get(msg.pixelformat)
        if bpp is not None:
            uncompressed = msg.width * msg.height * bpp
        else:
            # MJPEG — compute what it would be as BGR
            uncompressed = msg.width * msg.height * 3

        with self.lock:
            self.channel_stats[channel].record(
                msg_bytes=msg.size,
                uncompressed_bytes=uncompressed,
                pixel_format=msg.pixelformat,
                utime=msg.utime,
                width=msg.width,
                height=msg.height,
            )

    def _print_live(self):
        """Periodic live update."""
        with self.lock:
            channels = dict(self.channel_stats)

        for stats in channels.values():
            stats.tick_window()

        elapsed = time.time() - self.start_time
        remaining = max(0, self.duration - elapsed)

        print(f"\n--- {elapsed:.0f}s elapsed  ({remaining:.0f}s remaining) ---")
        if not channels:
            print("  (no messages received yet)")
            return

        total_mbps = sum(s.rate_mbps for s in channels.values())
        total_fps = sum(s.fps for s in channels.values())

        header = f"  {'Channel':<20} {'Format':<12} {'Res':>12} {'Msgs':>7} {'Avg KB':>8} {'Min KB':>8} {'Max KB':>8} {'Ratio':>7} {'Mbps':>7} {'FPS':>6}"
        print(header)
        print("  " + "-" * (len(header) - 2))

        for ch, stats in sorted(channels.items()):
            res = f"{stats.width}x{stats.height}" if stats.width else "?"
            ratio = f"{stats.compression_ratio:.1f}x" if stats.dominant_format == "MJPEG" else "  n/a"
            print(f"  {ch:<20} {stats.dominant_format:<12} {res:>12} "
                  f"{stats.msg_count:>7} {stats.avg_bytes/1024:>8.1f} "
                  f"{stats.min_bytes/1024:>8.1f} {stats.max_bytes/1024:>8.1f} "
                  f"{ratio:>7} {stats.rate_mbps:>7.2f} {stats.fps:>6.1f}")

        print(f"  {'TOTAL':<20} {'':<12} {'':>12} "
              f"{sum(s.msg_count for s in channels.values()):>7} "
              f"{'':>8} {'':>8} {'':>8} "
              f"{'':>7} {total_mbps:>7.2f} {total_fps:>6.1f}")

    def _print_summary(self):
        with self.lock:
            channels = dict(self.channel_stats)

        elapsed = time.time() - self.start_time
        print("\n" + "=" * 70)
        print(f"SUMMARY  ({elapsed:.1f}s, {len(channels)} channel(s))")
        print("=" * 70)

        if not channels:
            print("No messages received.")
            return

        total_msgs = sum(s.msg_count for s in channels.values())
        total_bytes = sum(s.total_bytes for s in channels.values())
        total_uncompressed = sum(s.total_uncompressed_bytes for s in channels.values())

        for ch, stats in sorted(channels.items()):
            print(f"\n  {ch}  [{stats.dominant_format}  {stats.width}x{stats.height}]")
            print(f"    Messages     : {stats.msg_count}")
            print(f"    Avg size     : {stats.avg_bytes/1024:.1f} KB")
            print(f"    Range        : {stats.min_bytes/1024:.1f} – {stats.max_bytes/1024:.1f} KB")
            print(f"    Total sent   : {stats.total_bytes/1e6:.1f} MB")
            if stats.dominant_format == "MJPEG":
                print(f"    Uncompressed : {stats.total_uncompressed_bytes/1e6:.1f} MB  "
                      f"(ratio {stats.compression_ratio:.1f}x)")
            print(f"    Avg rate     : {stats.total_bytes/elapsed/1e6:.2f} MB/s")
            print(f"    Avg FPS      : {stats.msg_count/elapsed:.1f}")

        print(f"\n  ALL CHANNELS")
        print(f"    Total messages : {total_msgs}")
        print(f"    Total sent     : {total_bytes/1e6:.1f} MB  "
              f"({total_bytes/elapsed/1e6:.2f} MB/s)")
        if any(s.dominant_format == "MJPEG" for s in channels.values()):
            ratio = total_uncompressed / total_bytes if total_bytes else 1.0
            print(f"    Uncompressed   : {total_uncompressed/1e6:.1f} MB  "
                  f"(overall ratio {ratio:.1f}x)")
            saving_gb_per_hour = (total_uncompressed - total_bytes) / elapsed / 1e9 * 3600
            print(f"    Storage saving : ~{saving_gb_per_hour:.1f} GB/hour vs uncompressed")
        print()

    def run(self):
        lc = lcm.LCM(self.lcm_url)
        lc.subscribe("UMANTA_.*", self._on_message)

        self.start_time = time.time()
        print(f"Listening on UMANTA_.* for {self.duration}s  (live update every {self.interval}s)")
        print("Ctrl+C to stop early and print summary.\n")

        # LCM handle loop in background thread
        def _lcm_loop():
            import select
            while not self.stop_event.is_set():
                r, _, _ = select.select([lc.fileno()], [], [], 0.1)
                if r:
                    lc.handle()

        t = threading.Thread(target=_lcm_loop, daemon=True)
        t.start()

        # Periodic live updates
        next_tick = time.time() + self.interval
        deadline = time.time() + self.duration

        try:
            while time.time() < deadline and not self.stop_event.is_set():
                now = time.time()
                if now >= next_tick:
                    self._print_live()
                    next_tick = now + self.interval
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass

        self.stop_event.set()
        self._print_summary()


def main():
    parser = argparse.ArgumentParser(
        description="Measure LCM message sizes on UMANTA_* channels.")
    parser.add_argument("--duration", type=int, default=30,
                        help="How long to listen in seconds (default: 30)")
    parser.add_argument("--interval", type=float, default=5.0,
                        help="Live update interval in seconds (default: 5)")
    parser.add_argument("--url", default="udpm://239.255.76.67:7667?ttl=0",
                        help="LCM URL")
    args = parser.parse_args()

    bench = LCMSizeBenchmark(
        lcm_url=args.url,
        duration=args.duration,
        interval=args.interval,
    )
    bench.run()


if __name__ == "__main__":
    main()
