#!/usr/bin/env bash
# =============================================================================
# Full end-to-end bench test with NO cameras: a recorded deployment video drives
# the DEPLOYED triton-detection detector, whose PER_CLASS_COUNT drives THIS repo's
# adaptive backseat, with a fake frontseat for depth. A live tethys_slate monitor
# shows the end-to-end info reaching the slate.
#
#   triton-detection/video_republisher --(MANTA_CENTER image_t)-->
#       triton-detection/single_cam_detection (GPU) --(PER_CLASS_COUNT)-->
#           +-- save_counts ----(_.planktivore_* + DETECTION_STATUS on tethys_slate)--> [monitor]
#           +-- backseat_app (adaptive) --(_.GoDown/_.YoYo* on tethys_slate)----------> [monitor]
#   sim_frontseat --(depth/lat/lon on Universal)--------------------------------------/
#
# save_counts.py mirrors the deployed pipeline: it is the ONLY thing that publishes
# DETECTION_STATUS (which feeds the backseat's detection-health monitor) and the
# _.planktivore_* concentration the frontseat reads. single_cam_detection.py alone
# publishes only PER_CLASS_COUNT.
#
#   ./scripts/run_backseat_video.sh                          # config strategy, first test clip
#   ./scripts/run_backseat_video.sh adaptive_yoyo --fps 10
#   ./scripts/run_backseat_video.sh hockey_stop --video /path/clip.mp4 --weights /path/model.pt
#
# Ctrl-C stops everything. Detector + republisher run on system python3 (the
# deployed env); backseat + sim + monitor run in this repo's venv.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"          # backseat / sim / slate monitor
SYS_PY="${SYS_PY:-python3}"                          # deployed detector + republisher (GPU stack)
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

DET_REPO="${DET_REPO:-/home/dsbi/software/triton-detection}"
CAM_CHANNEL="MANTA_CENTER"                           # the deployed single_cam_detection.py subscribes here
WEIGHTS="${WEIGHTS:-$DET_REPO/test_data/mbari452k_triton_yolo11s.pt}"
VIDEO=""; FPS="10"; STRATEGY=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --video)   VIDEO="$2"; shift 2 ;;
    --fps)     FPS="$2"; shift 2 ;;
    --weights) WEIGHTS="$2"; shift 2 ;;
    adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) STRATEGY="$1"; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done
[ -z "$VIDEO" ] && VIDEO="$(ls "$DET_REPO"/test_data/*.mp4 2>/dev/null | head -1)"
[ -f "$VIDEO" ]   || { echo "video not found: ${VIDEO:-<none in $DET_REPO/test_data>}" >&2; exit 1; }
[ -f "$WEIGHTS" ] || { echo "weights not found: $WEIGHTS" >&2; exit 1; }
[ -f "$DET_REPO/src/single_cam_detection.py" ] || { echo "detector not found in $DET_REPO/src" >&2; exit 1; }

PIDS=()
cleanup() {
  echo; echo "[test] stopping..."
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  pkill -f 'single_cam_detection.py' 2>/dev/null
  pkill -f 'save_counts.py'          2>/dev/null
  pkill -f 'video_republisher.py'    2>/dev/null
  pkill -f 'tools/sim_frontseat.py'  2>/dev/null
  pkill -f 'backseat_app/main.py'    2>/dev/null
}
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Backseat-on-video end-to-end test   bus=$LCM_DEFAULT_URL"
echo "  strategy=${STRATEGY:-<config default>}  channel=$CAM_CHANNEL  fps=$FPS"
echo "  video=$(basename "$VIDEO")   weights=$(basename "$WEIGHTS")"
echo "============================================="

# --- fake frontseat: depth/lat/lon so the strategy reacts ---
echo "[test] sim_frontseat (depth/lat/lon)..."
"$PYTHON" tools/sim_frontseat.py --quiet > /tmp/bsv_frontseat.log 2>&1 & PIDS+=($!)

# --- deployed detector (system python3, GPU): MANTA_CENTER -> PER_CLASS_COUNT ---
echo "[test] deployed detector (loading model ~10s)..."
( cd "$DET_REPO/src" && exec "$SYS_PY" single_cam_detection.py --weights "$WEIGHTS" ) > /tmp/bsv_detector.log 2>&1 & PIDS+=($!)
sleep 10

# --- deployed save_counts: PER_CLASS_COUNT -> DETECTION_STATUS + _.planktivore_* slate ---
# Same role as in the deployed run_triton_cam.sh: the detector publishes only
# PER_CLASS_COUNT, so save_counts is what feeds the backseat's detection-health
# monitor (DETECTION_STATUS) and the frontseat's concentration (_.planktivore_*).
echo "[test] save_counts (DETECTION_STATUS + _.planktivore_* -> tethys_slate)..."
( cd "$DET_REPO/src" && exec "$SYS_PY" save_counts.py ) > /tmp/bsv_save_counts.log 2>&1 & PIDS+=($!)

# --- deployed republisher: recorded video -> MANTA_CENTER ---
echo "[test] video_republisher -> $CAM_CHANNEL ..."
( cd "$DET_REPO/src" && exec "$SYS_PY" video_republisher.py --channel "$CAM_CHANNEL" \
    --video "$VIDEO" --loop --fps "$FPS" --lcm-url "$LCM_DEFAULT_URL" ) > /tmp/bsv_republisher.log 2>&1 & PIDS+=($!)

# --- adaptive backseat (venv): PER_CLASS_COUNT + depth -> tethys_slate ---
echo "[test] adaptive backseat (decisions -> /tmp/bsv_backseat.log)..."
"$PYTHON" backseat_app/main.py -c "$CONFIG" ${STRATEGY:+-s "$STRATEGY"} --no-ptvr > /tmp/bsv_backseat.log 2>&1 & PIDS+=($!)

sleep 2
echo "============================================="
echo "  tethys_slate (end-to-end) — Ctrl-C to stop. Backseat log: /tmp/bsv_backseat.log"
echo "============================================="
# Slate monitor in the background + wait: a SIGINT/SIGTERM to this launcher
# interrupts wait and runs the cleanup trap (a foreground monitor would defer it).
"$PYTHON" - <<'PY' &
import time, lcm
from lrauv.LCM.HandlerBase import LcmHandlerBase
hb = LcmHandlerBase()
def on_slate(ch, data):
    try: m = hb.decode(data)
    except Exception: return
    vars = {n: hb.get_variable(n, m).data[0] for n in hb.get_item_names(m)}
    if vars:
        ts = time.strftime('%H:%M:%S')
        body = "  ".join(f"{k}={v}" for k, v in vars.items())
        print(f"[slate {ts}] {body}", flush=True)
lc = lcm.LCM()
lc.subscribe("tethys_slate", on_slate)
while True:
    lc.handle_timeout(500)
PY
MON_PID=$!; PIDS+=("$MON_PID")
wait "$MON_PID"
