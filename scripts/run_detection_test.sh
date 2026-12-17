#!/usr/bin/env bash
# End-to-end test of the REAL detection node on recorded video (no camera/vehicle).
#
#   video_republisher.py --(MANTA_LEFT image_t)--> detection_node --(PER_CLASS_COUNT)--> monitor
#
# Starts the YOLO detection node and the video republisher on the config's LCM
# bus, then prints per-class counts as they are published and a totals summary on
# exit (Ctrl-C, or after --duration).
#
#   ./scripts/run_detection_test.sh                       # 452k model, looping default clip
#   ./scripts/run_detection_test.sh --duration 180        # auto-stop after 180s
#   ./scripts/run_detection_test.sh --video /path/clip.mp4 --weights weights/triton_v4/triton_v4.pt
#   ./scripts/run_detection_test.sh --fps 5 --once        # single pass, slower feed
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"   # unified repo venv (see scripts/make_venv.sh)
# cv2/ultralytics need libGLdispatch loaded early (static-TLS fix on aarch64).
export LD_PRELOAD="${LD_PRELOAD:-/lib/aarch64-linux-gnu/libGLdispatch.so.0}"
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

WEIGHTS="$REPO/weights/triton_v4/triton_v4.pt"  # default to the deployed Triton model
VIDEO=""
FPS="10"
DURATION=""          # empty -> run until Ctrl-C
LOOP="--loop"
LOAD_WAIT="${LOAD_WAIT:-9}"   # seconds to let YOLO load before feeding frames

while [[ $# -gt 0 ]]; do
  case "$1" in
    --video)    VIDEO="$2"; shift 2 ;;
    --weights)  WEIGHTS="$2"; shift 2 ;;
    --fps)      FPS="$2"; shift 2 ;;
    --duration) DURATION="$2"; shift 2 ;;
    --once)     LOOP=""; shift ;;
    -h|--help)  sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done

[[ -f "$WEIGHTS" ]] || { echo "weights not found: $WEIGHTS" >&2; exit 1; }
[[ -n "$VIDEO" && ! -f "$VIDEO" ]] && { echo "video not found: $VIDEO" >&2; exit 1; }

PIDS=()
cleanup() { echo; echo "[test] stopping..."; for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done; }
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Detection test   bus=$LCM_DEFAULT_URL"
echo "  weights=$(basename "$WEIGHTS")  fps=$FPS"
echo "  video=${VIDEO:-<default test_data clip>}"
[[ -n "$DURATION" ]] && echo "  duration=${DURATION}s" || echo "  duration=until Ctrl-C"
echo "============================================="

echo "[test] starting detection_node (loading model, ~${LOAD_WAIT}s)..."
$PYTHON backseat_app/detection/detection_node.py -c "$CONFIG" --weights "$WEIGHTS" &
PIDS+=($!)
sleep "$LOAD_WAIT"

echo "[test] starting video republisher..."
$PYTHON tools/video_republisher.py --fps "$FPS" --lcm-url "$LCM_DEFAULT_URL" $LOOP \
  ${VIDEO:+--video "$VIDEO"} &
PIDS+=($!)

echo "[test] watching PER_CLASS_COUNT..."
DURATION="$DURATION" $PYTHON - <<'PY'
import os, sys, time
from collections import Counter
import lcm
from mwt import per_class_count_t

dur = os.environ.get("DURATION") or ""
deadline = (time.time() + float(dur)) if dur else None
seen = []; totals = Counter(); hz = []

def on_count(channel, data):
    m = per_class_count_t.decode(data)
    cc = {c.class_name: c.count for c in m.class_counts}
    seen.append(cc); hz.append(m.inference_hz)
    for k, v in cc.items():
        totals[k] += v
    if cc:
        print("[PER_CLASS_COUNT] {:5.1f} Hz  {}".format(m.inference_hz, cc), flush=True)

lc = lcm.LCM()
lc.subscribe("PER_CLASS_COUNT", on_count)
try:
    while deadline is None or time.time() < deadline:
        lc.handle_timeout(500)
except KeyboardInterrupt:
    pass

avg = sum(hz) / len(hz) if hz else 0.0
nd = sum(1 for c in seen if c)
print("\n[summary] {} frames inferred, avg {:.2f} Hz; {} with >=1 detection."
      .format(len(seen), avg, nd), flush=True)
print("[summary] total detections by class:", flush=True)
for k, v in totals.most_common():
    print("    {:4d}  {}".format(v, k), flush=True)
if not totals:
    print("    (none)", flush=True)
PY
echo "[test] done."
