#!/usr/bin/env bash
# =============================================================================
# Actuation test: SIMULATED detection scenario driving the adaptive backseat.
#
# Runs the backseat (chosen strategy, with --no-ptvr so it does NOT launch
# ptvr_app_cmd -> run_sensors.sh -> camera+detector) and the scenario player on
# the LCM bus. The player injects repeatable PER_CLASS_COUNT + DETECTION_STATUS
# and an IMPORTANT syslog brief per step. Depth normally comes from the REAL
# frontseat.
#
# --sim-depth : ALSO start tools/sim_frontseat.py to publish a simulated depth
#   yo-yo, for OUT-OF-WATER / bench tests where no frontseat is present. DO NOT
#   use --sim-depth on the in-water vehicle: the real frontseat already supplies
#   depth and two sources would collide.
#
# No camera, no detector, no strobes (ever). SAFETY: on the vehicle this actuates
# a live vehicle. Load the frontseat mission that consumes the backseat intent
# (_.GoDown/_.YoYo*/_.InYoyoCircle) and be ready to abort.
#
#   ./scripts/run_backseat_scenario.sh adaptive_yoyo
#   ./scripts/run_backseat_scenario.sh circle_hotspot --scenario my.yaml
#   ./scripts/run_backseat_scenario.sh hockey_stop --once
#   ./scripts/run_backseat_scenario.sh adaptive_yoyo --sim-depth   # bench / out of water
# =============================================================================
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

STRATEGY="${1:-}"
case "$STRATEGY" in
  adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) shift ;;
  *) echo "usage: $0 <adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut> [--sim-depth] [--scenario F] [--once|--loop]" >&2
     exit 1 ;;
esac

# --sim-depth is consumed HERE (starts a bench depth source below); every other
# arg passes through to the scenario player.
SIM_DEPTH=0
PLAYER_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sim-depth) SIM_DEPTH=1; shift ;;
    *)           PLAYER_ARGS+=("$1"); shift ;;
  esac
done

PIDS=()
cleanup() { echo; echo "[scenario] stopping..."; for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done; }
trap cleanup EXIT INT TERM

echo "============================================="
echo "  In-water actuation test   bus=$LCM_DEFAULT_URL"
echo "  strategy=$STRATEGY   (real frontseat supplies depth)"
echo "============================================="

echo "[scenario] starting backseat (strategy=$STRATEGY)"
$PYTHON backseat_app/main.py -c "$CONFIG" -s "$STRATEGY" --no-ptvr & PIDS+=($!)

if [[ "$SIM_DEPTH" -eq 1 ]]; then
  echo "[scenario] --sim-depth: starting tools/sim_frontseat.py (BENCH depth source; do NOT use in water)"
  $PYTHON tools/sim_frontseat.py --quiet & PIDS+=($!)
fi

sleep 2  # let the backseat subscribe before we publish

echo "[scenario] starting detection-scenario player"
$PYTHON tools/sim_detection_scenario.py -c "$CONFIG" --strategy "$STRATEGY" "${PLAYER_ARGS[@]}" & PIDS+=($!)

echo "[scenario] running. Ctrl-C to stop."
echo "[scenario] watch syslog+commands:"
echo "  LCM_DEFAULT_URL='$LCM_DEFAULT_URL' PYTHONPATH='$REPO:$REPO/lrauv' $PYTHON tools/lcm_monitor.py"
# Fail-fast: return as soon as ANY child exits (e.g. the player finishing a
# --once run, or the backseat crashing) so the EXIT trap tears the rest down
# instead of leaving the backseat / sim_frontseat lingering.
wait -n
