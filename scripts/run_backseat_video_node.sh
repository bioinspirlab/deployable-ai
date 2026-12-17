#!/usr/bin/env bash
# =============================================================================
# End-to-end bench/lab test with NO cameras, driving THIS repo's detection_node
# (the deployable detector) on recorded video, with a simulated frontseat:
#
#   tools/video_republisher --(MANTA_CENTER image_t/BGR)-->
#       backseat_app/detection/detection_node (GPU) --(PER_CLASS_COUNT
#           + DETECTION_STATUS + _.planktivore_* on tethys_slate)-->
#       backseat_app (adaptive, --no-ptvr) --(_.GoDown/_.YoYo* on tethys_slate)--> [monitor]
#   tools/sim_frontseat --(depth/lat/lon on Universal)----------------------------/
#
# Unlike run_backseat_video.sh (which drives the DEPLOYED triton-detection
# single_cam_detection.py), this exercises THIS repo's detection_node + app_cfg
# config. Everything runs in the unified repo venv.
#
#   ./scripts/run_backseat_video_node.sh                          # config strategy, first test clip, app_cfg weights
#   ./scripts/run_backseat_video_node.sh adaptive_yoyo --fps 10
#   ./scripts/run_backseat_video_node.sh hockey_stop --video /path/clip.mp4 --weights weights/triton_v4/triton_v4.pt
#
# Ctrl-C stops everything. Run with the live camera/backseat service STOPPED
# (so nothing else publishes MANTA_CENTER).
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"
# detection_node AND video_republisher both import cv2 -> need the static-TLS LD_PRELOAD;
# the detector also needs the CUDA libs. Scoped to those two (NOT the backseat/sim/monitor).
DET_ENV="LD_PRELOAD=/lib/aarch64-linux-gnu/libGLdispatch.so.0 LD_LIBRARY_PATH=/usr/local/cuda-11.4/lib64"
# detection_node subscribes to detection.cam_channel — publish the video on the SAME channel.
CAM_CHANNEL="$(grep -E '^[[:space:]]*cam_channel:' "$CONFIG" | head -1 | cut -d\' -f2)"
CAM_CHANNEL="${CAM_CHANNEL:-MANTA_CENTER}"

VIDEO=""; FPS="10"; STRATEGY=""; WEIGHTS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --video)   VIDEO="$2"; shift 2 ;;
    --fps)     FPS="$2"; shift 2 ;;
    --weights) WEIGHTS="$2"; shift 2 ;;
    adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) STRATEGY="$1"; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done

[ -x "$PYTHON" ] || { echo "venv python not found: $PYTHON (run scripts/make_venv.sh)" >&2; exit 1; }
[ -f "$REPO/backseat_app/detection/detection_node.py" ] || { echo "detection_node.py not found" >&2; exit 1; }
[ -z "$VIDEO" ] || [ -f "$VIDEO" ] || { echo "video not found: $VIDEO" >&2; exit 1; }

PIDS=()
cleanup() {
  echo; echo "[test] stopping..."
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  pkill -f 'tools/video_republisher.py'  2>/dev/null
  pkill -f 'detection/detection_node.py' 2>/dev/null
  pkill -f 'tools/sim_frontseat.py'      2>/dev/null
  pkill -f 'backseat_app/main.py'        2>/dev/null
}
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Backseat-on-video via detection_node   bus=$LCM_DEFAULT_URL"
echo "  strategy=${STRATEGY:-<config default>}  channel=$CAM_CHANNEL  fps=$FPS"
echo "  weights=${WEIGHTS:-<app_cfg default>}   video=${VIDEO:-<first test_data clip>}"
echo "============================================="

# --- fake frontseat: depth/lat/lon so the strategy reacts ---
echo "[test] sim_frontseat (depth/lat/lon)..."
"$PYTHON" tools/sim_frontseat.py --quiet > /tmp/bsvn_frontseat.log 2>&1 & PIDS+=($!)

# --- detection_node (venv + cv2/CUDA env): CAM_CHANNEL -> PER_CLASS_COUNT ---
echo "[test] detection_node (loads model on cuda:0 ~10s)..."
env $DET_ENV "$PYTHON" "$REPO/backseat_app/detection/detection_node.py" -c "$CONFIG" ${WEIGHTS:+--weights "$WEIGHTS"} \
    > /tmp/bsvn_detector.log 2>&1 & PIDS+=($!)
sleep 10

# --- video_republisher (venv + cv2 env): recorded video -> CAM_CHANNEL (image_t/BGR) ---
echo "[test] video_republisher -> $CAM_CHANNEL ..."
env $DET_ENV "$PYTHON" tools/video_republisher.py --channel "$CAM_CHANNEL" --loop --fps "$FPS" \
    --lcm-url "$LCM_DEFAULT_URL" ${VIDEO:+--video "$VIDEO"} > /tmp/bsvn_republisher.log 2>&1 & PIDS+=($!)

# --- adaptive backseat (venv): PER_CLASS_COUNT + depth -> tethys_slate ---
echo "[test] adaptive backseat (decisions -> /tmp/bsvn_backseat.log)..."
"$PYTHON" backseat_app/main.py -c "$CONFIG" ${STRATEGY:+-s "$STRATEGY"} --no-ptvr > /tmp/bsvn_backseat.log 2>&1 & PIDS+=($!)

sleep 2
echo "============================================="
echo "  tethys_slate (end-to-end) — Ctrl-C to stop. Backseat log: /tmp/bsvn_backseat.log"
echo "============================================="
# Slate monitor backgrounded + wait so a SIGINT/SIGTERM runs the cleanup trap.
"$PYTHON" - <<'PY' &
import time, lcm
from lrauv.LCM.HandlerBase import LcmHandlerBase
hb = LcmHandlerBase()
def on_slate(ch, data):
    try: m = hb.decode(data)
    except Exception: return
    vals = {n: hb.get_variable(n, m).data[0] for n in hb.get_item_names(m)}
    if vals:
        print(f"[slate {time.strftime('%H:%M:%S')}] " + "  ".join(f"{k}={v}" for k, v in vals.items()), flush=True)
lc = lcm.LCM()
lc.subscribe("tethys_slate", on_slate)
while True:
    lc.handle_timeout(500)
PY
MON_PID=$!; PIDS+=("$MON_PID")
wait "$MON_PID"
