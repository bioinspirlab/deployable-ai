#!/usr/bin/env bash
# =============================================================================
# Test THIS repo's adaptive backseat against the DEPLOYED, known-good sensor
# pipeline (bioinsp-triton-cam camera + triton-detection detector).
#
#   run_triton_cam.sh (camera -> MANTA_* -> detector -> PER_CLASS_COUNT)
#        |                                                     |
#        +--- (this launcher owns it) --------------- adaptive backseat (reacts)
#   sim_frontseat (--sim only) --(depth/lat/lon)-------------/
#
# The backseat runs in the FOREGROUND so its strategy decisions stream live; its
# own ptvr_app_cmd is disabled (--no-ptvr) so it does NOT also launch a camera
# (exactly one process may open the CSI cameras). Everything is torn down on exit.
#
#   ./scripts/run_backseat_deployed.sh                 # config's strategy, vehicle frontseat
#   ./scripts/run_backseat_deployed.sh adaptive_yoyo --sim   # bench: sim frontseat for depth
#   ./scripts/run_backseat_deployed.sh hockey_stop
#
# Override the deployed sensor script path with RUN_TRITON_CAM=/path/...
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"          # adaptive backseat runs in the unified venv
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"
# Deployed sensor launcher (its own system-python env). The /home/dsbi/run_triton_cam.sh
# symlink is dangling post-rename, so default to the real lowercase path.
RUN_TRITON_CAM="${RUN_TRITON_CAM:-/home/dsbi/software/triton_cam_scripts/run_triton_cam.sh}"

STRATEGY=""; SIM=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sim) SIM=1; shift ;;
    adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) STRATEGY="$1"; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1 (strategy is adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut)" >&2; exit 1 ;;
  esac
done

[ -x "$RUN_TRITON_CAM" ] || { echo "deployed sensor script not found/executable: $RUN_TRITON_CAM" >&2; exit 1; }
[ -x "$PYTHON" ] || { echo "venv python not found: $PYTHON (run scripts/make_venv.sh)" >&2; exit 1; }

PIDS=()
cleanup() {
  echo; echo "[test] stopping (tearing down sensors + frontseat)..."
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  # run_triton_cam.sh was started in its own session — kill the whole group...
  [ -n "${SENS_PID:-}" ] && kill -- -"$SENS_PID" 2>/dev/null
  # ...and belt-and-suspenders by command pattern (the deployed pipeline detaches children)
  pkill -f 'run_triton_cam.sh'              2>/dev/null
  pkill -f 'single_cam_detection.py'        2>/dev/null
  pkill -f 'save_counts.py'                 2>/dev/null
  pkill -f 'bioinsp-triton-cam/triton/main.py' 2>/dev/null
  pkill -f 'lcm_logger.sh'                  2>/dev/null
  pkill -f 'tools/sim_frontseat.py'         2>/dev/null
}
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Backseat-on-deployed-sensors test   bus=$LCM_DEFAULT_URL"
echo "  strategy=${STRATEGY:-<config default>}   frontseat=$([ $SIM -eq 1 ] && echo 'sim (bench)' || echo 'real/vehicle')"
echo "  sensors=$RUN_TRITON_CAM"
echo "============================================="

# --- bench frontseat (depth/lat/lon) so the strategy has vehicle state to react to ---
if [ "$SIM" -eq 1 ]; then
  echo "[test] starting sim_frontseat (bench depth/lat/lon)..."
  "$PYTHON" tools/sim_frontseat.py --quiet > /tmp/bsd_frontseat.log 2>&1 & PIDS+=($!)
fi

# --- deployed camera + detector (its own env). New session so we can group-kill it ---
echo "[test] starting deployed sensors (camera + detector)..."
setsid "$RUN_TRITON_CAM" > /tmp/bsd_sensors.log 2>&1 & SENS_PID=$!
PIDS+=("$SENS_PID")

sleep 2
echo "============================================="
echo "  BACKSEAT (adaptive) — decisions stream below; Ctrl-C to stop everything"
echo "  sensors log: /tmp/bsd_sensors.log   frontseat log: /tmp/bsd_frontseat.log"
echo "============================================="
# Backseat in the background + wait: a SIGINT/SIGTERM to this launcher interrupts wait
# and runs cleanup, tearing down the backseat too (a foreground backseat would defer the
# trap until it exits). --no-ptvr: the launcher owns the sensors, so the backseat must not
# also launch them. Its stdout (strategy decisions) still streams to this terminal.
"$PYTHON" backseat_app/main.py -c "$CONFIG" ${STRATEGY:+-s "$STRATEGY"} --no-ptvr &
BACKSEAT_PID=$!; PIDS+=("$BACKSEAT_PID")
wait "$BACKSEAT_PID"
