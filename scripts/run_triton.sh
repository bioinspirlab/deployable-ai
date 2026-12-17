#!/bin/bash
# =============================================================================
# Triton payload startup 
# =============================================================================

# Uncomment to disable starting up the payload
# exit

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" 
RUNNING_LOG=/home/dsbi/triton_cam_running_log.log
DETECTION_LOG=/home/dsbi/triton_detection_log.log
BACKSEAT_LOG=/home/dsbi/triton_backseat_log.log

source /home/dsbi/.bashrc

export SHELL=/bin/bash
export JETSON_CUDA_ARCH_BIN=8.7
# Vimba transport — REQUIRED for the cameras. Source the system VimbaX profile so
# the path tracks the installed VimbaX version (was hard-coded to a stale path).
[ -f /etc/profile.d/VimbaX_GenTL_Path_64bit.sh ] && . /etc/profile.d/VimbaX_GenTL_Path_64bit.sh
export HOME=/home/dsbi
export LOGNAME=dsbi
export USER=dsbi
export LANG=en_US.UTF-8
# NOTE: LD_LIBRARY_PATH (CUDA) is intentionally NOT exported globally — see the
# detection-node launch below. Exporting it (or LD_PRELOAD) globally makes the
# Allied Vision CSI camera's GenTL transport fail with GenTLUnspecified.
export PATH=/home/dsbi/.local/bin:/usr/local/cuda-11.4/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/usr/local/games:/snap/bin
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
export JETSON_L4T=35.4.1
export JETSON_JETPACK=5.1.2

cd "$REPO"
# $REPO -> `lrauv`/`mwt` symlinks; $REPO/lrauv (helper root) -> helper top-level imports.
export PYTHONPATH="$REPO:$REPO/lrauv"
# Unified repo venv (uv, py3.8) runs all modules — see scripts/make_venv.sh.
VENV_PY="$REPO/.venv/bin/python"

CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

# --- Mission (backseat strategy) selection ---
STRATEGY="${1:-${STRATEGY:-$(grep -E '^active_strategy:' "$CONFIG" | cut -d\' -f2)}}"
case "$STRATEGY" in
  adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut) ;;
  *) echo "run_triton.sh: invalid strategy '$STRATEGY' (use adaptive_yoyo|circle_hotspot|hockey_stop|expanding_donut)" >&2; exit 1 ;;
esac

date >> $RUNNING_LOG
echo "run_triton.sh invoked. LCM=$LCM_DEFAULT_URL CONFIG=$CONFIG STRATEGY=$STRATEGY" >> $RUNNING_LOG
echo "Listing environment variables:" >> $RUNNING_LOG
env >> $RUNNING_LOG

# --- Backseat (owns the sensor pipeline) ---
# The backseat itself launches the ptvr pipeline via cfg 'ptvr_app_cmd'
# (-> scripts/run_sensors.sh), which brings up the detector + camera + lcm logger.
# So run_triton starts ONLY the backseat. Do NOT also launch the detector/camera
# here: two camera drivers would fight over the CSI devices (GenTLUnspecified /
# "libcsi: Tried to open an unavailable device").
echo "starting backseat app (strategy=$STRATEGY); it launches the sensor pipeline via ptvr_app_cmd" >> $BACKSEAT_LOG
exec "$VENV_PY" "$REPO/backseat_app/main.py" -c "$CONFIG" -s "$STRATEGY" >> $BACKSEAT_LOG 2>&1
