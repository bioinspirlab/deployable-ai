#!/usr/bin/env bash
# =============================================================================
# Test THIS repo's adaptive backseat + THIS repo's detection_node against the
# DEPLOYED camera, sourced from the bioinsp-triton-cam git submodule (instead of
# the now-removed in-tree camera/ copy).
#
#   bioinsp-triton-cam/triton/main.py  (camera + manta_republisher daemon thread)
#        --(MANTA_LEFT, decoded RGB image_t)-->
#   backseat_app/detection/detection_node.py (GPU)  --(PER_CLASS_COUNT
#        + DETECTION_STATUS + _.planktivore_* on tethys_slate)-->
#   backseat_app/main.py (adaptive)  --(_.GoDown/_.YoYo* on tethys_slate)-->
#   sim_frontseat (--sim only) --(depth/lat/lon on Universal)----------------/
#
# The submodule camera runs in this repo's unified venv (vmbpy is installed
# there); the detector + backseat + sim use the same venv. The backseat's own
# ptvr_app_cmd is disabled (--no-ptvr) so the launcher owns the sensors (exactly
# one process may open the CSI cameras). Everything is torn down on exit.
#
#   ./scripts/run_backseat_bioinsp.sh                       # config strategy, vehicle frontseat
#   ./scripts/run_backseat_bioinsp.sh adaptive_yoyo --sim   # bench: sim frontseat for depth
#   ./scripts/run_backseat_bioinsp.sh hockey_stop
#
# Override the camera python with CAM_PY=/path/to/python (e.g. the bioinsp repo's
# own .venv) if the unified venv is missing a dep the camera needs.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
export PYTHONPATH="$REPO:$REPO/lrauv"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"          # detector / backseat / sim (unified venv)
CAM_PY="${CAM_PY:-$REPO/.venv/bin/python}"          # submodule camera (same venv by default)
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

CAM_DIR="$REPO/bioinsp-triton-cam/triton"           # submodule camera entry point
MWT_DIR="$REPO/bioinsp-triton-cam/mwt-lcm-types"    # submodule LCM types (bindings generated below)
LCMGEN="$REPO/.venv/bin/lcm-gen"
# Detector-only env (cv2 static-TLS fix + CUDA libs). Applied via `env` on the
# detector line ONLY — exported globally these make the CSI GenTL transport fail
# with GenTLUnspecified (see scripts/run_sensors.sh).
DET_ENV="LD_PRELOAD=/lib/aarch64-linux-gnu/libGLdispatch.so.0 LD_LIBRARY_PATH=/usr/local/cuda-11.4/lib64"

STRATEGY=""; SIM=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sim) SIM=1; shift ;;
    adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) STRATEGY="$1"; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1 (strategy is adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut)" >&2; exit 1 ;;
  esac
done

[ -f "$CAM_DIR/main.py" ] || { echo "submodule camera not found: $CAM_DIR/main.py (run: git submodule update --init --recursive)" >&2; exit 1; }
[ -x "$PYTHON" ] || { echo "venv python not found: $PYTHON (run scripts/make_venv.sh)" >&2; exit 1; }

# The submodule ships only *.lcm; the `mwt` python bindings are generated (gitignored
# upstream). Generate them once if missing so the camera's `from mwt import image_t` works.
if [ ! -f "$MWT_DIR/mwt/image_t.py" ]; then
  echo "[test] generating mwt LCM python bindings in submodule..."
  ( cd "$MWT_DIR" && "$LCMGEN" -p --ppath . *.lcm ) || { echo "lcm-gen failed in $MWT_DIR" >&2; exit 1; }
fi

PIDS=()
cleanup() {
  echo; echo "[test] stopping (tearing down camera + detector + frontseat)..."
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  # the camera was started in its own session — kill the whole group...
  [ -n "${CAM_PID:-}" ] && kill -- -"$CAM_PID" 2>/dev/null
  # ...and belt-and-suspenders by command pattern
  pkill -f 'bioinsp-triton-cam/triton/main.py' 2>/dev/null
  pkill -f 'manta_republisher'                 2>/dev/null
  pkill -f 'detection/detection_node.py'       2>/dev/null
  pkill -f 'tools/sim_frontseat.py'            2>/dev/null
  pkill -f 'backseat_app/main.py'              2>/dev/null
}
trap cleanup EXIT INT TERM

echo "============================================="
echo "  Backseat + detection_node on SUBMODULE camera   bus=$LCM_DEFAULT_URL"
echo "  strategy=${STRATEGY:-<config default>}   frontseat=$([ $SIM -eq 1 ] && echo 'sim (bench)' || echo 'real/vehicle')"
echo "  camera=$CAM_DIR  (CAM_PY=$CAM_PY)"
echo "============================================="

# --- bench frontseat (depth/lat/lon) so the strategy has vehicle state to react to ---
if [ "$SIM" -eq 1 ]; then
  echo "[test] starting sim_frontseat (bench depth/lat/lon)..."
  "$PYTHON" tools/sim_frontseat.py --quiet > /tmp/bsb_frontseat.log 2>&1 & PIDS+=($!)
fi

# --- this repo's detector (unified venv + scoped CUDA env): MANTA_LEFT -> PER_CLASS_COUNT ---
echo "[test] starting detection_node (loads model on cuda:0)..."
env $DET_ENV "$PYTHON" "$REPO/backseat_app/detection/detection_node.py" -c "$CONFIG" \
    > /tmp/bsb_detector.log 2>&1 & PIDS+=($!)

# --- submodule camera (new session, clean env + VimbaX GenTL; NO CUDA/LD_PRELOAD) ---
# Operator camera knobs from app_cfg.yaml -> camera CLI flags (deployment name / frame rate /
# profile). Same single-file translation as run_sensors.sh. Unset keys -> camera_config.yaml default.
CAM_ARGS_STR="$("$PYTHON" - "$REPO/$CONFIG" <<'PY'
import sys, yaml, shlex
d = yaml.safe_load(open(sys.argv[1])) or {}
dep = d.get('deployment', {}) or {}
cam = d.get('camera', {}) or {}
out = []
if dep.get('prefix'):     out += ['--deployment-prefix', str(dep['prefix'])]
if dep.get('base_path'):  out += ['--base-path', str(dep['base_path'])]
if cam.get('frame_rate') is not None: out += ['--frame-rate', str(cam['frame_rate'])]
if cam.get('profile'):    out += ['--profile', str(cam['profile'])]
if cam.get('video_streaming') is not None: out += ['--video-streaming', 'on' if cam['video_streaming'] else 'off']
print(' '.join(shlex.quote(x) for x in out))
PY
)"
echo "[test] starting bioinsp submodule camera (VimbaX init ~minutes); camera args: ${CAM_ARGS_STR:-<none>}"
export CAM_DIR CAM_PY CAM_ARGS_STR
setsid bash -c '
  unset LD_PRELOAD LD_LIBRARY_PATH   # CSI GenTL transport fails if these (CUDA) are set
  [ -f /etc/profile.d/VimbaX_GenTL_Path_64bit.sh ] && . /etc/profile.d/VimbaX_GenTL_Path_64bit.sh
  eval "set -- $CAM_ARGS_STR"
  cd "$CAM_DIR" && exec "$CAM_PY" main.py --verbose "$@"
' > /tmp/bsb_camera.log 2>&1 &
CAM_PID=$!; PIDS+=("$CAM_PID")

sleep 5
echo "============================================="
echo "  BACKSEAT (adaptive) — decisions stream below; Ctrl-C to stop everything"
echo "  camera log: /tmp/bsb_camera.log   detector log: /tmp/bsb_detector.log"
echo "============================================="
# Backseat in the background + wait: SIGINT/SIGTERM interrupts wait and runs cleanup
# (a foreground backseat would defer the trap until it exits). --no-ptvr: the launcher
# owns the sensors, so the backseat must not also launch them.
"$PYTHON" backseat_app/main.py -c "$CONFIG" ${STRATEGY:+-s "$STRATEGY"} --no-ptvr &
BACKSEAT_PID=$!; PIDS+=("$BACKSEAT_PID")
wait "$BACKSEAT_PID"
