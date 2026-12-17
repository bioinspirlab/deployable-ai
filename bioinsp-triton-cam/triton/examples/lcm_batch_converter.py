"""
lcm_batch_converter.py — Batch convert LCM image logs to synchronized H.265 MP4 chunks.

Processes all *.lcmlog files in a directory (in filename/timestamp order), extracts
MJPEG frames from the 3 camera channels, and writes synchronized ~1.3 GB H.265 MP4
chunks per camera.  Chunk boundaries fall only on complete trigger events (all 3 cameras
within 50 ms) so Cam1/Cam2/Cam3 chunks are always time-aligned.

Segments never span source logs: output names carry the SOURCE LOG's timestamp
with a per-log segment index, e.g. Triton_56_lcm_20260604T001507Z.lcmlog →
Triton_56_20260604T001507Z_Cam1_0625C2_0000.mp4 (then _0001, ... if the log
exceeds the chunk size target).

Reading and encoding overlap: sealed chunks are encoded by a background thread
(all 3 cameras as concurrent ffmpeg processes) while the main thread keeps
reading the next chunk from the log. MP4s are encoded to the local temp dir
first (so the faststart rewrite never touches a network share) and then moved
to the output directory.

Supports resume via a conversion_manifest.json written after each completed segment.

Usage:
    python lcm_batch_converter.py --log-dir /path/to/lcm_logs [options]

    --log-dir         Directory containing *.lcmlog files
    --output          Output directory for MP4s (default: ../recordings/ next to log-dir)
    --prefix          Mission prefix (default: auto-extracted from first log filename)
    --target-gb       Target chunk size per camera in GB (default: 1.3)
    --encoder         nvenc (GPU, default) or x265 (CPU)
    --crf             Quality: x265 CRF / nvenc CQ — lower = better (default: 22;
                      measured best size/fidelity trade on deployment footage)
    --preset          Encoder preset (x265: ultrafast/medium/slow, default medium;
                      nvenc: p1-p7, default p4)
    --tmpdir          Temp directory for intermediate JPEGs and local encodes
                      (default: /dev/shm if present, else system tmp)
    --start-date      Only process logs on or after YYYYMMDD (UTC)
    --end-date        Only process logs on or before YYYYMMDD (UTC)
    --dry-run         Print plan without encoding anything
    --scan-only       List logs and estimate sizes/segments from file stats only (no LCM reads)
    --max-logs N      Process at most N logs (useful for dry-run testing)
    --manifest PATH   Override manifest path (default: {log_dir}/../{prefix}_conversion_manifest.json)
"""

import sys
import os
import argparse
import subprocess
import tempfile
import shutil
import json
import glob
import re
import queue
import threading
from datetime import datetime, timezone

sys.path.insert(0, '/home/ahinduja/.cache/uv/archive-v0/oqB-nOXl40IDO58nPuby9')
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'mwt-lcm-types'))

import lcm
from mwt.image_t import image_t

# Camera channels → (cam_label, cam_id)
CAMERAS = {
    'UMANTA_0625C2': ('Cam1', '0625C2'),
    'UMANTA_0625C3': ('Cam2', '0625C3'),
    'UMANTA_067ED4': ('Cam3', '067ED4'),
}
TRIGGER_WINDOW_US = 50_000   # 50 ms — frames within this window = same trigger event
MANIFEST_FILENAME = 'conversion_manifest.json'


def decoder_args(encoder: str) -> list[str]:
    """ffmpeg input-side option block (placed before -i).

    For nvenc, decode the MJPEG on the GPU (NVDEC) and keep frames in GPU
    memory all the way to the encoder — CPU JPEG decode is otherwise the
    pipeline bottleneck. Decode output is pixel-identical to the CPU path
    (verified max diff ±1 on deployment frames). Camera JPEGs are 4:2:0;
    NVDEC would reject 4:2:2.
    """
    if encoder == 'nvenc':
        return ['-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda',
                '-c:v', 'mjpeg_cuvid']
    return []


def encoder_args(encoder: str, crf: int, preset: str | None) -> list[str]:
    """ffmpeg encoder option block for the chosen encoder.

    nvenc preset p4: measured identical size and PSNR to p6 on deployment
    frames, but 2.4x faster — 3 concurrent encodes (~309 fps) keep up with
    a gigabit network feed (~330 fps).
    """
    if encoder == 'nvenc':
        return ['-c:v', 'hevc_nvenc',
                '-preset', preset or 'p4', '-tune', 'hq',
                '-rc', 'constqp', '-qp', str(crf),
                '-b_ref_mode', 'middle', '-spatial-aq', '1']
    return ['-c:v', 'libx265', '-crf', str(crf), '-preset', preset or 'medium']


# ── Conversion manifest ───────────────────────────────────────────────────────

class ConversionManifest:
    """Tracks completed segments and calibration state for resume support."""

    def __init__(self, path: str):
        self.path = path
        self.data = {
            'prefix': '',
            'compression_ratio': 0.5,
            'completed_segments': [],
            'last_completed_log': None,
        }
        if os.path.exists(path):
            with open(path) as f:
                self.data = json.load(f)

    def save(self):
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)

    @property
    def segment_count(self) -> int:
        return len(self.data['completed_segments'])

    @property
    def last_completed_log(self) -> str | None:
        return self.data.get('last_completed_log')

    @property
    def compression_ratio(self) -> float:
        return self.data['compression_ratio']

    def update_ratio(self, ratio: float):
        # Exponential moving average so ratio adapts to content changes
        self.data['compression_ratio'] = 0.7 * self.data['compression_ratio'] + 0.3 * ratio

    def record_segment(self, seg: dict):
        self.data['completed_segments'].append(seg)

    def set_last_log(self, log_name: str):
        self.data['last_completed_log'] = log_name

    def set_prefix(self, prefix: str):
        self.data['prefix'] = prefix


# ── Chunk accumulator ─────────────────────────────────────────────────────────

class ChunkAccumulator:
    """
    Collects JPEG frames (already written to disk) and ffconcat manifests for one chunk.
    Frames are added one complete trigger group at a time to guarantee camera sync.
    """

    def __init__(self, tmpdir_base: str, dry_run: bool = False):
        self.tmpdir = tempfile.mkdtemp(dir=tmpdir_base, prefix='lcm_chunk_')
        # {channel: [(jpg_path, utime_us), ...]}
        self.frame_lists: dict[str, list] = {ch: [] for ch in CAMERAS}
        # Total JPEG bytes written per camera (for size estimation)
        self.jpeg_bytes: dict[str, int] = {ch: 0 for ch in CAMERAS}
        self.first_utime: int | None = None
        self.last_utime: int | None = None
        self._group_count = 0
        self._dry_run = dry_run

    def add_trigger_group(self, group: dict[str, tuple[int, bytes]]):
        """
        Add one complete trigger group (all 3 cameras, same trigger event).
        group = {channel: (utime_us, jpeg_bytes)}.
        In dry_run mode skips the JPEG disk write since flush() never reads them.
        """
        for ch, (utime, jpeg_data) in group.items():
            cam_label, _ = CAMERAS[ch]
            idx = len(self.frame_lists[ch])
            jpg_path = os.path.join(self.tmpdir, cam_label, f'{idx:06d}.jpg')
            if not self._dry_run:
                cam_dir = os.path.join(self.tmpdir, cam_label)
                os.makedirs(cam_dir, exist_ok=True)
                with open(jpg_path, 'wb') as f:
                    f.write(jpeg_data)
            self.frame_lists[ch].append((jpg_path, utime))
            self.jpeg_bytes[ch] += len(jpeg_data)
            if self.first_utime is None:
                self.first_utime = utime
            self.last_utime = utime
        self._group_count += 1

    def estimated_size_gb(self, ratio: float) -> float:
        """Average per-camera estimated H.265 size in GB."""
        if not self.jpeg_bytes:
            return 0.0
        avg_jpeg = sum(self.jpeg_bytes.values()) / len(self.jpeg_bytes)
        return avg_jpeg * ratio / 1e9

    def duration_us(self) -> int:
        """Wall-clock span of this chunk in microseconds (0 if empty)."""
        if self.first_utime is None or self.last_utime is None:
            return 0
        return self.last_utime - self.first_utime

    def first_utc_str(self) -> str:
        """First frame's capture time as YYYYMMDDTHHMMSSZ (UTC)."""
        dt = datetime.fromtimestamp(self.first_utime / 1e6, tz=timezone.utc)
        return dt.strftime('%Y%m%dT%H%M%SZ')

    @property
    def frame_count(self) -> dict[str, int]:
        return {ch: len(frames) for ch, frames in self.frame_lists.items()}

    @property
    def is_empty(self) -> bool:
        return self._group_count == 0

    def flush(self, output_dir: str, prefix: str, log_ts: str, seg_idx: int,
              encoder: str, crf: int, preset: str | None,
              dry_run: bool = False) -> dict | None:
        """
        Encode all 3 cameras to MP4 (as concurrent ffmpeg processes), then move
        the results to output_dir. Encoding targets the local tmpdir so the
        faststart rewrite never touches a network share.
        Filenames carry this chunk's first-frame capture time and the per-log
        segment index (seg_idx). log_ts is retained only for the encode-failure
        error message and the manifest entry. Returns segment stats dict, or
        None on failure. Cleans up tmpdir after successful encode.
        """
        if self.is_empty:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            return None

        ts = self.first_utc_str()

        output_files = {}
        total_jpeg = sum(self.jpeg_bytes.values())
        total_h265 = 0

        jobs = []   # (ch, cam_label, filename, local_path, proc, stderr_path)
        for ch, frames in self.frame_lists.items():
            cam_label, cam_id = CAMERAS[ch]
            filename = f'{prefix}_{ts}_{cam_label}_{cam_id}_{seg_idx:05d}.mp4'

            if dry_run:
                print(f'    [DRY RUN] Would encode → {filename}  '
                      f'({len(frames)} frames, ~{self.jpeg_bytes[ch]/1e6:.0f} MB JPEG input)')
                output_files[cam_label] = filename
                continue

            manifest_path = os.path.join(self.tmpdir, f'{cam_label}_manifest.txt')
            with open(manifest_path, 'w') as f:
                f.write('ffconcat version 1.0\n')
                for i, (jpg_path, utime) in enumerate(frames):
                    if i < len(frames) - 1:
                        duration_s = (frames[i + 1][1] - utime) / 1e6
                    else:
                        duration_s = (frames[-1][1] - frames[-2][1]) / 1e6 if len(frames) > 1 else 0.1
                    f.write(f"file '{jpg_path}'\nduration {duration_s:.6f}\n")

            local_path = os.path.join(self.tmpdir, filename)
            cmd = [
                'ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-nostats',
                *decoder_args(encoder),
                '-f', 'concat', '-safe', '0', '-i', manifest_path,
                *encoder_args(encoder, crf, preset),
                '-vsync', 'vfr',
                '-tag:v', 'hvc1',
                '-movflags', '+faststart',
                local_path,
            ]
            print(f'    Encoding {cam_label} → {filename}')
            stderr_path = os.path.join(self.tmpdir, f'{cam_label}_ffmpeg.log')
            stderr_f = open(stderr_path, 'w')
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_f)
            jobs.append((ch, cam_label, filename, local_path, proc, stderr_f, stderr_path))

        failed = False
        for ch, cam_label, filename, local_path, proc, stderr_f, stderr_path in jobs:
            proc.wait()
            stderr_f.close()
            if proc.returncode != 0:
                with open(stderr_path) as f:
                    err = f.read()
                print(f'    ERROR encoding {cam_label}:\n{err[-800:]}')
                failed = True
        if failed:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            return None

        # Free the JPEG staging space before the (slow) moves to the share
        for ch in self.frame_lists:
            shutil.rmtree(os.path.join(self.tmpdir, CAMERAS[ch][0]), ignore_errors=True)

        for ch, cam_label, filename, local_path, proc, _, _ in jobs:
            size_bytes = os.path.getsize(local_path)
            shutil.move(local_path, os.path.join(output_dir, filename))
            total_h265 += size_bytes
            output_files[cam_label] = filename
            print(f'    {cam_label}: {len(self.frame_lists[ch])} frames, '
                  f'{size_bytes/1e6:.1f} MB')

        # Always clean staging — in real mode the MP4s have already moved off,
        # in dry-run mode we never wrote MP4s but the staged JPEGs need to go.
        shutil.rmtree(self.tmpdir, ignore_errors=True)

        actual_ratio = total_h265 / total_jpeg if total_jpeg > 0 else 0.5

        return {
            'log_ts': ts,
            'seg_idx': seg_idx,
            'start_utime': self.first_utime,
            'end_utime': self.last_utime,
            'start_utc': datetime.fromtimestamp(
                self.first_utime / 1e6, tz=timezone.utc).strftime('%Y%m%dT%H%M%SZ'),
            'files': output_files,
            'frame_counts': {CAMERAS[ch][0]: len(f) for ch, f in self.frame_lists.items()},
            'jpeg_bytes': {CAMERAS[ch][0]: self.jpeg_bytes[ch] for ch in CAMERAS},
            'actual_ratio': actual_ratio,
            'trigger_groups': self._group_count,
        }

    def cleanup(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)


# ── Log discovery ─────────────────────────────────────────────────────────────

def log_ts_str(log_path: str) -> str:
    """'..._lcm_20260602T164542Z.lcmlog' → '20260602T164542Z' ('' if unparseable)."""
    m = re.search(r'_(\d{8}T\d{6}Z)', os.path.basename(log_path))
    return m.group(1) if m else ''


def extract_prefix(log_path: str) -> str:
    """'Triton_56_lcm_20260602T164542Z.lcmlog' → 'Triton_56'"""
    name = os.path.basename(log_path)
    m = re.match(r'^(.+?)_lcm_', name)
    return m.group(1) if m else name.split('.')[0]


def log_date(log_path: str) -> str | None:
    """Extract YYYYMMDD from log filename, or None if not parseable."""
    m = re.search(r'_(\d{8})T', os.path.basename(log_path))
    return m.group(1) if m else None


def scan_logs(log_dir: str, start_date: str | None, end_date: str | None) -> list[str]:
    """Return sorted list of .lcmlog paths, filtered by date range."""
    paths = sorted(glob.glob(os.path.join(log_dir, '*.lcmlog')))
    if not paths:
        return []

    # Auto-filter: reject logs whose date is more than 1 year before the newest log
    dates = [log_date(p) for p in paths]
    valid_dates = [d for d in dates if d]
    if valid_dates:
        newest = max(valid_dates)
        newest_year = int(newest[:4])
        paths = [p for p, d in zip(paths, dates)
                 if d and int(d[:4]) >= newest_year - 1]

    if start_date:
        paths = [p for p in paths if (log_date(p) or '') >= start_date]
    if end_date:
        paths = [p for p in paths if (log_date(p) or '') <= end_date]

    return paths


# ── Scan-only report ─────────────────────────────────────────────────────────

def log_timestamp(log_path: str) -> datetime | None:
    """Parse UTC timestamp from log filename, e.g. '...lcm_20260602T164542Z.lcmlog'."""
    m = re.search(r'_(\d{8}T\d{6}Z)', os.path.basename(log_path))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def scan_and_report(logs: list[str], target_gb: float,
                    camera_fraction: float = 0.75, ratio: float = 0.5):
    """
    Print a quick inventory of logs and estimates without reading any LCM data.

    Estimates use:
      - Duration from filename timestamps (consecutive log gaps)
      - JPEG data ≈ log_size × camera_fraction (fraction of log that is camera channels)
      - H.265 output ≈ JPEG × ratio per camera
    """
    print(f'\n{"#":>4}  {"Log file":<55}  {"Size":>7}  {"Duration":>9}  '
          f'{"~Segs":>6}  {"~H265/cam":>10}')
    print('-' * 100)

    timestamps = [log_timestamp(p) for p in logs]
    total_size = 0
    total_jpeg_per_cam = 0.0
    total_segs = 0

    for i, log_path in enumerate(logs):
        name = os.path.basename(log_path)
        size_bytes = os.path.getsize(log_path)
        total_size += size_bytes

        # Duration: gap to next log capped by file-size estimate to handle recording gaps.
        # Assume ~12 MB/s total log rate (3 cams × 350 KB/frame × 10fps + overhead).
        size_est_s = size_bytes / (12 * 1e6)
        if i < len(logs) - 1 and timestamps[i] and timestamps[i + 1]:
            gap_s = (timestamps[i + 1] - timestamps[i]).total_seconds()
            dur_s = min(gap_s, size_est_s * 1.5)  # cap at 1.5× size estimate to handle gaps
        else:
            dur_s = size_est_s

        dur_str = f'{int(dur_s // 60)}m{int(dur_s % 60):02d}s'

        jpeg_per_cam = size_bytes * camera_fraction / 3   # estimated JPEG bytes for one camera
        total_jpeg_per_cam += jpeg_per_cam
        h265_gb = jpeg_per_cam * ratio / 1e9
        segs = max(1, round(h265_gb / target_gb + 0.5))
        total_segs += segs

        print(f'{i+1:>4}  {name:<55}  {size_bytes/1e9:>6.1f}G  {dur_str:>9}  '
              f'{segs:>6}  {h265_gb:>8.2f} GB')

    total_h265_gb = total_jpeg_per_cam * ratio / 1e9
    print('-' * 100)
    print(f'{"TOTAL":>4}  {len(logs)} logs{" " * 49}  {total_size/1e12:>6.2f}T  '
          f'{"":>9}  {total_segs:>6}  {total_h265_gb:>8.1f} GB')
    print(f'\nAssumptions: camera fraction={camera_fraction:.0%} of log,  '
          f'H.265 compression ratio={ratio:.2f},  target={target_gb:.1f} GB/chunk/camera')
    print('(Run a real --dry-run on a few logs to calibrate these estimates.)')


# ── Main processing loop ──────────────────────────────────────────────────────

def process_logs(logs: list[str], manifest: ConversionManifest,
                 output_dir: str, prefix: str, target_gb: float,
                 chunk_duration_us: int, dive_gap_us: int,
                 encoder: str, crf: int, preset: str | None,
                 tmpdir: str, dry_run: bool):

    seg_count = manifest.segment_count

    # Resume: skip logs that were fully processed before the last completed log
    last_done = manifest.last_completed_log
    if last_done:
        last_done_names = [os.path.basename(p) for p in logs]
        if last_done in last_done_names:
            skip_until = last_done_names.index(last_done) + 1
            print(f'Resuming from log index {skip_until} '
                  f'(skipping {skip_until} already-processed logs)')
            logs = logs[skip_until:]
        else:
            print(f'Warning: last_completed_log "{last_done}" not found in current log list — '
                  f'starting from beginning of provided logs')

    if not logs:
        print('No logs to process.')
        return

    # ── Background encoder ───────────────────────────────────────────────────
    # The main thread reads LCM events and stages JPEGs; sealed chunks are
    # handed to a worker thread that runs ffmpeg and moves the MP4s to the
    # output dir, so network reads and encoding overlap. chunk_slots caps live
    # chunks at 2 (one filling + one encoding) to bound tmpdir usage.
    encode_queue: queue.Queue = queue.Queue()
    chunk_slots = threading.BoundedSemaphore(2)
    state = {'error': None, 'ratio': manifest.compression_ratio}
    state_lock = threading.Lock()

    def encoder_worker():
        # Main thread owns last_completed_log advancement (see end-of-log handler);
        # this worker only records segments and updates the compression-ratio EMA.
        while True:
            item = encode_queue.get()
            if item is None:
                return
            chk, log_ts, seg_idx = item
            try:
                seg = chk.flush(output_dir, prefix, log_ts, seg_idx,
                                encoder, crf, preset, dry_run)
                if seg is None:
                    raise RuntimeError(f'segment {log_ts}_{seg_idx:05d} failed to encode')
                if not dry_run:
                    with state_lock:
                        if seg.get('actual_ratio'):
                            manifest.update_ratio(seg['actual_ratio'])
                            state['ratio'] = manifest.compression_ratio
                            print(f'  Calibrated compression ratio → {state["ratio"]:.3f}')
                        manifest.record_segment(seg)
                        manifest.save()
            except Exception as e:
                chk.cleanup()
                with state_lock:
                    state['error'] = str(e)
            finally:
                chunk_slots.release()

    worker = threading.Thread(target=encoder_worker, daemon=True)
    worker.start()

    chunk_slots.acquire()
    chunk = ChunkAccumulator(tmpdir, dry_run=dry_run)
    pending: dict[str, tuple[int, bytes]] = {}   # {channel: (utime, jpeg_bytes)}
    current_log_name: str | None = None
    current_log_ts = ''

    # Segment indexing is per-DIVE, not per-log. Chunks may span lcmlog boundaries
    # whenever the gap between consecutive frames stays below `dive_gap_us`; a
    # larger gap forces a dive-boundary seal and resets `dive_seg_idx` to 0.
    # On resume, recover both from the manifest's most recent completed segment.
    if manifest.data['completed_segments']:
        last_seg = manifest.data['completed_segments'][-1]
        dive_seg_idx = last_seg['seg_idx'] + 1
        dive_last_utime: int | None = last_seg['end_utime']
    else:
        dive_seg_idx = 0
        dive_last_utime = None

    def seal_chunk(force: bool = False):
        nonlocal chunk, seg_count, dive_seg_idx, dive_last_utime
        if chunk.is_empty:
            return
        if not (force or chunk.duration_us() >= chunk_duration_us):
            return

        print(f'\n  → Queueing segment {chunk.first_utc_str()}_{dive_seg_idx:05d} for encode '
              f'({chunk._group_count} trigger groups, '
              f'{chunk.duration_us()/1e6:.1f}s span)')
        dive_last_utime = chunk.last_utime    # snapshot before rebinding `chunk`
        encode_queue.put((chunk, current_log_ts, dive_seg_idx))
        seg_count += 1
        dive_seg_idx += 1
        chunk_slots.acquire()    # blocks until the encoder frees a slot
        chunk = ChunkAccumulator(tmpdir, dry_run=dry_run)

    def abort_if_failed():
        with state_lock:
            err = state['error']
        if err:
            chunk.cleanup()
            print(f'\n  Encoding failed ({err}) — stopping.')
            sys.exit(1)

    total_logs = len(logs)
    for log_idx, log_path in enumerate(logs):
        log_name = os.path.basename(log_path)
        current_log_name = log_name
        current_log_ts = log_ts_str(log_path)
        expecting_first_triplet = True   # gate for the dive-boundary check
        print(f'\n[{log_idx+1}/{total_logs}] {log_name}  '
              f'({os.path.getsize(log_path)/1e9:.1f} GB)')

        try:
            event_log = lcm.EventLog(log_path, 'r')
        except Exception as e:
            print(f'  Cannot open log: {e} — skipping')
            continue

        events_read = 0
        groups_committed = 0

        for event in event_log:
            if event.channel not in CAMERAS:
                continue

            try:
                msg = image_t.decode(event.data)
            except Exception:
                continue

            ch = event.channel
            utime = msg.utime
            jpeg_data = bytes(msg.data)

            # Add to pending trigger group
            if ch not in pending:
                pending[ch] = (utime, jpeg_data)
            else:
                # Frame already seen for this camera in this group — close old group first
                # (handles case where trigger group is incomplete and a new trigger starts)
                pending[ch] = (utime, jpeg_data)

            # Check if we have a complete trigger group (all 3 cams within 50ms)
            if len(pending) == len(CAMERAS):
                utimes = [t for t, _ in pending.values()]
                spread_us = max(utimes) - min(utimes)
                if spread_us <= TRIGGER_WINDOW_US:
                    # Dive-boundary check on the first triplet of each new log: if
                    # the gap from the last committed frame's utime exceeds the
                    # threshold, we treat it as a new dive — seal whatever's open
                    # and reset the segment index to 0. Compare against the open
                    # chunk's last frame when available (it carries any tail
                    # frames added since the most recent seal); fall back to the
                    # last sealed segment's end_utime only when the chunk is
                    # empty (e.g. just-resumed from manifest).
                    if expecting_first_triplet:
                        expecting_first_triplet = False
                        triplet_utime = min(utimes)
                        prev_utime = chunk.last_utime if chunk.last_utime is not None \
                            else dive_last_utime
                        if prev_utime is not None and \
                                (triplet_utime - prev_utime) > dive_gap_us:
                            gap_min = (triplet_utime - prev_utime) / 1e6 / 60
                            print(f'\n  ── Dive boundary detected '
                                  f'(gap {gap_min:.1f} min) — resetting index to 0 ──')
                            seal_chunk(force=True)     # close out the prior dive
                            dive_seg_idx = 0           # override the +1 from seal_chunk
                    # Complete group — commit to chunk
                    chunk.add_trigger_group(dict(pending))
                    pending.clear()
                    groups_committed += 1
                    seal_chunk()
                    abort_if_failed()
                else:
                    # Spread too large — discard oldest camera's frame and try again
                    oldest_ch = min(pending, key=lambda c: pending[c][0])
                    pending.pop(oldest_ch)

            events_read += 1

        # End of this lcmlog. Don't force-seal: the open chunk may continue into
        # the next log if the dive is ongoing. Just record that this log's
        # frames are fully consumed, so resume can skip it on restart.
        abort_if_failed()
        print(f'  Events read: {events_read}, trigger groups committed: {groups_committed}')
        if not dry_run:
            with state_lock:
                manifest.set_last_log(log_name)
                manifest.save()

    # Flush whatever's left in the open chunk — this is the dataset tail
    # (the final dive's last segment, may be shorter than chunk_duration_us).
    seal_chunk(force=True)
    encode_queue.put(None)
    worker.join()
    abort_if_failed()
    chunk.cleanup()   # the post-seal accumulator is empty — drop its tmpdir

    if not dry_run:
        with state_lock:
            manifest.save()
    print(f'\nDone. {seg_count} segments written to {output_dir}')


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description='Batch convert LCM logs to synchronized H.265 MP4 chunks')
    parser.add_argument('--log-dir', required=True,
                        help='Directory containing *.lcmlog files')
    parser.add_argument('--output', default=None,
                        help='Output directory (default: ../recordings/ next to log-dir)')
    parser.add_argument('--prefix', default=None,
                        help='Mission prefix, e.g. Triton_56 (auto-extracted if omitted)')
    parser.add_argument('--target-gb', type=float, default=1.3,
                        help='Target chunk size per camera in GB — used only by --scan-only '
                             'estimates; actual sealing is duration-based (default: 1.3)')
    parser.add_argument('--chunk-min', type=float, default=5.0,
                        help='Seal each chunk at this many minutes of wall-clock content '
                             '(default: 5.0, matches the original Triton recordings)')
    parser.add_argument('--dive-gap-min', type=float, default=3.0,
                        help='If consecutive frames are separated by more than this many '
                             'minutes of wall-clock, treat it as a dive boundary: force-seal '
                             'the open chunk and reset the segment index to 0. '
                             '(default: 3.0 — matches the typical post-surface cold-boot time '
                             'for computer + camera drivers between dives)')
    parser.add_argument('--encoder', choices=['nvenc', 'x265'], default='nvenc',
                        help='Video encoder: nvenc (GPU, default) or x265 (CPU)')
    parser.add_argument('--crf', type=int, default=22,
                        help='Quality: x265 CRF / nvenc CQ — lower = better (default: 22; '
                             'cq22 measured better SSIM than cq18 at 30%% smaller files '
                             'on dark deployment footage)')
    parser.add_argument('--preset', default=None,
                        help='Encoder preset (x265: ultrafast/medium/slow, default medium; '
                             'nvenc: p1-p7, default p4)')
    parser.add_argument('--tmpdir', default=None,
                        help='Temp directory for intermediate JPEGs and local encodes '
                             '(default: /dev/shm if present, else system tmp)')
    parser.add_argument('--start-date', default=None,
                        help='Process logs on or after YYYYMMDD (UTC)')
    parser.add_argument('--end-date', default=None,
                        help='Process logs on or before YYYYMMDD (UTC)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Print plan without encoding')
    parser.add_argument('--scan-only', action='store_true',
                        help='List logs and estimate segments from file sizes only (no LCM reads)')
    parser.add_argument('--max-logs', type=int, default=None,
                        help='Process at most N logs (useful for dry-run testing)')
    parser.add_argument('--manifest', default=None,
                        help='Path to conversion manifest JSON (default: '
                             '{log_dir}/../{prefix}_conversion_manifest.json)')
    args = parser.parse_args()

    log_dir = os.path.abspath(args.log_dir)

    logs = scan_logs(log_dir, args.start_date, args.end_date)
    if not logs:
        print(f'No .lcmlog files found in {log_dir} matching date filters.')
        sys.exit(1)

    prefix = args.prefix or extract_prefix(logs[0])

    print(f'LCM log dir:  {log_dir}')
    print(f'Prefix:       {prefix}')
    print(f'Logs found:   {len(logs)}')

    if args.scan_only:
        if args.max_logs:
            logs = logs[:args.max_logs]
            print(f'(showing first {len(logs)} logs)')
        scan_and_report(logs, args.target_gb)
        return

    if args.output:
        output_dir = os.path.abspath(args.output)
    else:
        output_dir = os.path.join(os.path.dirname(log_dir), 'recordings')

    os.makedirs(output_dir, exist_ok=True)
    if args.tmpdir:
        tmpdir = args.tmpdir
    elif os.path.isdir('/dev/shm'):
        tmpdir = '/dev/shm'    # RAM-backed staging — no disk I/O for JPEGs/encodes
    else:
        tmpdir = tempfile.gettempdir()

    if args.max_logs:
        logs = logs[:args.max_logs]
        print(f'(limited to first {len(logs)} logs via --max-logs)')

    # Manifest lives in the parent of the log dir (on the network drive) so any
    # machine that mounts the share can resume.  Falls back to --manifest override.
    if args.manifest:
        manifest_path = os.path.abspath(args.manifest)
    else:
        manifest_path = os.path.join(
            os.path.dirname(log_dir), f'{prefix}_conversion_manifest.json')

    manifest = ConversionManifest(manifest_path)
    manifest.set_prefix(prefix)

    codec_name = 'hevc_nvenc' if args.encoder == 'nvenc' else 'libx265'
    preset_name = args.preset or ('p4' if args.encoder == 'nvenc' else 'medium')
    quality_knob = 'CQ' if args.encoder == 'nvenc' else 'CRF'

    print(f'Output dir:   {output_dir}')
    print(f'Manifest:     {manifest_path}')
    print(f'Temp dir:     {tmpdir}')
    print(f'Logs to process: {len(logs)}')
    print(f'Chunk duration: {args.chunk_min:.1f} min per segment')
    print(f'Dive gap:     {args.dive_gap_min:.1f} min (reset index on gaps exceeding this)')
    print(f'Codec:        {codec_name}  {quality_knob}={args.crf}  preset={preset_name}')
    print(f'Segments completed in prior runs: {manifest.segment_count}')
    if args.dry_run:
        print('[DRY RUN MODE — no files will be written]\n')

    for i, p in enumerate(logs):
        size_gb = os.path.getsize(p) / 1e9
        print(f'  [{i+1:03d}] {os.path.basename(p)}  ({size_gb:.1f} GB)')

    print()
    chunk_duration_us = int(args.chunk_min * 60 * 1_000_000)
    dive_gap_us = int(args.dive_gap_min * 60 * 1_000_000)
    process_logs(logs, manifest, output_dir, prefix, args.target_gb,
                 chunk_duration_us, dive_gap_us,
                 args.encoder, args.crf, args.preset, tmpdir, args.dry_run)


if __name__ == '__main__':
    main()
