#!/usr/bin/env bash
# =============================================================================
# Full-loop bench test — the real pipeline with the CAMERA swapped for recorded
# video. Use when you're not in the water (no live organisms): a test clip drives
# the real YOLO detector, whose counts drive the backseat strategy, with a fake
# frontseat supplying depth/lat/lon so the strategy actually reacts.
#
#   video_republisher --(MANTA_LEFT image_t)--> detection_node --(PER_CLASS_COUNT)-->
#       backseat (strategy)   <--(depth/lat/lon Universal)-- sim_frontseat
#
# The backseat runs in the FOREGROUND so you can watch its decisions live
# (e.g. adaptive_yoyo "Flipping to ASCENT/DESCENT", hockey_stop "Target detected").
#
#   ./scripts/run_loop_test.sh                         # adaptive_yoyo, loop default clip
#   ./scripts/run_loop_test.sh hockey_stop                # pick the strategy
#   ./scripts/run_loop_test.sh adaptive_yoyo --video /path/clip.mp4 --fps 5
#
# Ctrl-C stops everything. Mirrors run_triton.sh's node set, camera -> republisher.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"   # unified repo venv
export LD_PRELOAD="${LD_PRELOAD:-/lib/aarch64-linux-gnu/libGLdispatch.so.0}"  # cv2 static-TLS fix
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

STRATEGY="${1:-adaptive_yoyo}"
case "$STRATEGY" in adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) shift 2>/dev/null || true ;;
  --*) STRATEGY="adaptive_yoyo" ;;   # first arg was an option, not a strategy
  *) echo "invalid strategy '$STRATEGY' (adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut)" >&2; exit 1 ;;
esac

VIDEO=""; FPS="10"; WEIGHTS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --video)   VIDEO="$2"; shift 2 ;;
    --fps)     FPS="$2"; shift 2 ;;
    --weights) WEIGHTS="$2"; shift 2 ;;   # e.g. weights/triton_v4/triton_v4.pt
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done
[[ -n "$VIDEO" && ! -f "$VIDEO" ]] && { echo "video not found: $VIDEO" >&2; exit 1; }
[[ -n "$WEIGHTS" && ! -f "$WEIGHTS" ]] && { echo "weights not found: $WEIGHTS" >&2; exit 1; }

PIDS=()
cleanup(){ echo; echo "[loop] stopping..."; for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done; }
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Full-loop test   bus=$LCM_DEFAULT_URL"
echo "  strategy=$STRATEGY   camera=video_republisher (fps=$FPS)"
echo "  video=${VIDEO:-<default test_data clip>}"
echo "============================================="

# --- fake frontseat: depth/lat/lon so the strategy has vehicle state to react to
echo "[loop] starting sim_frontseat (depth/lat/lon)..."
$PYTHON tools/sim_frontseat.py --quiet > /tmp/loop_frontseat.log 2>&1 & PIDS+=($!)

# --- real YOLO detector (GPU): MANTA_LEFT -> PER_CLASS_COUNT
echo "[loop] starting detection_node (GPU, loading model ~10s)..."
$PYTHON backseat_app/detection/detection_node.py -c "$CONFIG" ${WEIGHTS:+--weights "$WEIGHTS"} \
  > /tmp/loop_detection.log 2>&1 & PIDS+=($!)
sleep 10

# --- camera stand-in: republish a test video onto MANTA_LEFT
echo "[loop] starting video_republisher -> MANTA_LEFT..."
$PYTHON tools/video_republisher.py --fps "$FPS" --loop --lcm-url "$LCM_DEFAULT_URL" \
  ${VIDEO:+--video "$VIDEO"} > /tmp/loop_republisher.log 2>&1 & PIDS+=($!)

sleep 2
echo "============================================="
echo "  BACKSEAT (strategy=$STRATEGY) — watching its decisions live; Ctrl-C to stop"
echo "  side logs: /tmp/loop_{frontseat,detection,republisher}.log"
echo "============================================="
# backseat in FOREGROUND so its strategy decisions stream to your terminal
exec $PYTHON backseat_app/main.py -c "$CONFIG" -s "$STRATEGY"
