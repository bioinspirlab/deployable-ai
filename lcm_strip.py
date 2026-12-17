#!/usr/bin/env python3
"""Copy LCM log files without the camera image channels.

The output is a valid LCM log (same event headers, numbers and timestamps), readable by lcm-logplayer,
lcm-spy and the Python lcm.EventLog. Image payloads are skipped with seeks, so a 21 GB part takes seconds.
Inputs are opened read-only and never modified or deleted; OUT_DIR must be a different directory.
Existing outputs are skipped, so an interrupted run can be restarted. Standard library only.

    python3 lcm_strip.py OUT_DIR LOG [LOG ...]
    python3 lcm_strip.py --drop '^UMANTA_' --dry-run OUT_DIR /path/to/*.lcmlog*
"""
import argparse
import os
import re
import struct
import sys
from collections import Counter

SYNC = 0xEDA1DA01
HDR = struct.Struct('>IqqII')  # sync, event number, utime, channel length, data length


def strip(src, dst, drop, dry_run):
    kept, dropped, size_kept = Counter(), Counter(), 0
    resyncs = 0
    tmp = dst + '.partial'
    out = None if dry_run else open(tmp, 'xb')
    with open(src, 'rb') as f:
        while True:
            pos = f.tell()
            h = f.read(HDR.size)
            if len(h) < HDR.size:
                break
            sync, _, _, cl, dl = HDR.unpack(h)
            if sync != SYNC:
                # Truncated or corrupt event: scan forward to the next sync word.
                resyncs += 1
                f.seek(pos + 1)
                buf = f.read(1 << 20)
                i = buf.find(struct.pack('>I', SYNC))
                if i < 0:
                    if len(buf) < 4:
                        break
                    f.seek(pos + 1 + len(buf) - 3)
                else:
                    f.seek(pos + 1 + i)
                continue
            chan = f.read(cl)
            name = chan.decode(errors='replace')
            if drop.search(name):
                f.seek(dl, os.SEEK_CUR)
                dropped[name] += dl
                continue
            data = f.read(dl)
            if len(data) < dl:
                break
            kept[name] += 1
            size_kept += HDR.size + cl + dl
            if out:
                out.write(h + chan + data)
    if out:
        out.close()
        os.replace(tmp, dst)  # only complete files get the final name
    return kept, dropped, size_kept, resyncs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('out_dir')
    ap.add_argument('logs', nargs='+')
    ap.add_argument('--drop', default='^UMANTA_', help="regex of channels to leave out (default: '^UMANTA_')")
    ap.add_argument('--dry-run', action='store_true', help='report channels and sizes, write nothing')
    a = ap.parse_args()
    drop = re.compile(a.drop)
    out_dir = os.path.realpath(a.out_dir)
    for src in a.logs:
        if os.path.dirname(os.path.realpath(src)) == out_dir:
            sys.exit(f'OUT_DIR must differ from the input directory: {src}')
    if not a.dry_run:
        os.makedirs(out_dir, exist_ok=True)
    for src in a.logs:
        dst = os.path.join(out_dir, os.path.basename(src))
        if not a.dry_run and os.path.exists(dst):
            print(f'{os.path.basename(src)}: already done, skipped')
            continue
        if os.path.exists(dst + '.partial'):
            os.remove(dst + '.partial')  # leftover of an interrupted run, in OUT_DIR only
        kept, dropped, size, resyncs = strip(src, dst, drop, a.dry_run)
        mb_in = os.path.getsize(src) / 1e6
        print(f'{os.path.basename(src)}: {mb_in:.0f} MB -> {size / 1e6:.1f} MB, resyncs {resyncs}')
        print('  kept   ' + ', '.join(f'{k} {v}' for k, v in sorted(kept.items())))
        print('  dropped ' + ', '.join(f'{k} {v / 1e9:.1f} GB' for k, v in sorted(dropped.items())))


if __name__ == '__main__':
    main()
