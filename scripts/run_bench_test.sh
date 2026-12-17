#!/usr/bin/env bash
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
# $REPO -> `lrauv`/`mwt` symlinks; $REPO/lrauv (helper root) -> helper top-level imports.
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"   # unified repo venv (see scripts/make_venv.sh)
# cv2/ultralytics need libGLdispatch loaded early (static-TLS fix on aarch64).
export LD_PRELOAD="${LD_PRELOAD:-/lib/aarch64-linux-gnu/libGLdispatch.so.0}"
CONFIG="backseat_app/config/app_cfg.yaml"

# --- defaults from the shared config ---
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"
DEFAULT_STRATEGY="$(grep -E '^active_strategy:' "$CONFIG" | cut -d\' -f2)"
DEFAULT_SOURCE="$(grep -E '^detection_source:' "$CONFIG" | sed -E "s/.*:[[:space:]]*'?([a-zA-Z_]+)'?.*/\1/")"

STRATEGY="$DEFAULT_STRATEGY"
SOURCE="$DEFAULT_SOURCE"
PLAY=""
SPEED="1.0"
CHANNELS=""
DEPTH_SIM=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) STRATEGY="$1"; shift ;;
    --source)   SOURCE="$2"; shift 2 ;;
    --play)     PLAY="$2"; shift 2 ;;
    --speed)    SPEED="$2"; shift 2 ;;
    --channels) CHANNELS="$2"; shift 2 ;;
    --depth-sim) DEPTH_SIM=1; shift ;;
    -h|--help)  sed -n '2,33p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done

case "$STRATEGY" in adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) ;; *)
  echo "invalid strategy '$STRATEGY'" >&2; exit 1 ;; esac

case "$SOURCE" in
  triton)  PRODUCER="backseat_app/detection/detection_node.py" ;;
  virtual) PRODUCER="" ;;
  *) echo "invalid --source '$SOURCE' (triton|virtual)" >&2; exit 1 ;;
esac
[[ -n "$PLAY" && ! -f "$PLAY" ]] && { echo "log file not found: $PLAY" >&2; exit 1; }

PIDS=()
cleanup() { echo; echo "[test] stopping..."; for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done; }
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Backseat test   bus=$LCM_DEFAULT_URL"
echo "  strategy=$STRATEGY  source=$SOURCE"
[[ -n "$PLAY" ]] && echo "  replay=$PLAY (speed ${SPEED}x)"
[[ "$DEPTH_SIM" -eq 1 ]] && echo "  depth-sim=on"
echo "============================================="

# --- producer (detector or virtual sensor) ---
if [[ -n "$PRODUCER" ]]; then
  echo "[test] starting producer: $PRODUCER"
  $PYTHON "$PRODUCER" -c "$CONFIG" & PIDS+=($!)
else
  echo "[test] source=virtual — backseat runs the virtual sensor in-process"
fi

# --- backseat app ---
echo "[test] starting backseat (strategy=$STRATEGY, source=$SOURCE)"
$PYTHON backseat_app/main.py -c "$CONFIG" -s "$STRATEGY" --source "$SOURCE" & PIDS+=($!)

# --- optional fake depth driver ---
if [[ "$DEPTH_SIM" -eq 1 ]]; then
  echo "[test] starting fake depth driver (tools/sim_frontseat.py)"
  $PYTHON tools/sim_frontseat.py & PIDS+=($!)
fi

sleep 2  # let subscribers come up before replay

# --- drive it: replay a log (foreground) or wait for Ctrl-C ---
if [[ -n "$PLAY" ]]; then
  echo "[test] replaying log... (Ctrl-C to stop early)"
  if [[ -n "$CHANNELS" ]]; then
    lcm-logplayer -l "$LCM_DEFAULT_URL" -s "$SPEED" -e "$CHANNELS" "$PLAY"
  else
    lcm-logplayer -l "$LCM_DEFAULT_URL" -s "$SPEED" "$PLAY"
  fi
  echo "[test] replay finished."
else
  echo "[test] running. Start the camera on the same bus. Ctrl-C to stop."
  echo "[test] watch flow:  LCM_DEFAULT_URL='$LCM_DEFAULT_URL' PYTHONPATH='$REPO:$REPO/lrauv' $PYTHON tools/lcm_monitor.py"
  wait
fi
