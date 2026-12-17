#!/bin/bash
# =============================================================================
# Sensor (ptvr) pipeline —  camera + detection
# =============================================================================

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if RUNNING_LOG="$("$REPO/scripts/new_log.sh" "$REPO" cam)" && [ -n "$RUNNING_LOG" ]; then :; else
  RUNNING_LOG=/home/dsbi/triton_cam_running_log.log
  echo "new_log.sh cam failed; appending to $RUNNING_LOG" >> "$RUNNING_LOG"
fi
if DETECTION_LOG="$("$REPO/scripts/new_log.sh" "$REPO" detection)" && [ -n "$DETECTION_LOG" ]; then :; else
  DETECTION_LOG=/home/dsbi/triton_detection_log.log
  echo "new_log.sh detection failed; appending to $DETECTION_LOG" >> "$DETECTION_LOG"
fi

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
# NOTE: LD_LIBRARY_PATH (CUDA) and LD_PRELOAD are NOT exported globally — they are
# applied per-process to the detector only (see below). Exported globally they make
# the Allied Vision CSI camera's GenTL transport fail with GenTLUnspecified.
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
# Camera comes from the bioinsp-triton-cam submodule (the in-tree camera/ copy was removed).
# Override CAM_DIR=/path/to/triton to point at a different camera checkout.
CAM_DIR="${CAM_DIR:-$REPO/bioinsp-triton-cam/triton}"
# Detector-only env: LD_PRELOAD (cv2 static-TLS fix) + CUDA lib path. Applied via
# `env` on the detection_node line, NOT exported — the CSI camera's GenTL transport
# fails with GenTLUnspecified if it inherits them (camera works standalone w/o them).
DET_ENV="LD_PRELOAD=/lib/aarch64-linux-gnu/libGLdispatch.so.0 LD_LIBRARY_PATH=/usr/local/cuda-11.4/lib64"
CONFIG="backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)"

date >> "$RUNNING_LOG"
echo "run_sensors.sh invoked. LCM=$LCM_DEFAULT_URL" >> "$RUNNING_LOG"

# Kill our background children (detector + lcm logger) when this script exits — e.g.
# the foreground camera crashes/stops — or is signalled. Without this they get
# reparented to init and pile up across runs (stale detectors + lcm-loggers that
# keep writing logs). lcm_logger.sh has its own SIGTERM trap that stops its
# lcm-logger, so a plain kill propagates correctly.
PIDS=()
cleanup() {
    echo "run_sensors.sh: stopping child processes (${PIDS[*]})" >> "$RUNNING_LOG"
    for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
    sleep 2
    for p in "${PIDS[@]}"; do kill -9 "$p" 2>/dev/null; done
}
trap cleanup EXIT INT TERM

# --- Detection ---
echo "starting detection node" >> "$DETECTION_LOG"
env $DET_ENV "$VENV_PY" "$REPO/backseat_app/detection/detection_node.py" -c "$CONFIG" >> "$DETECTION_LOG" 2>&1 &
PIDS+=($!)

sleep 20

# --- Camera driver (bioinsp-triton-cam submodule) ---
# The submodule ships only *.lcm; generate the mwt python bindings once if missing
# (gitignored upstream) so the camera's `from mwt import image_t` works.
MWT_DIR="$REPO/bioinsp-triton-cam/mwt-lcm-types"
if [ ! -f "$MWT_DIR/mwt/image_t.py" ]; then
    echo "generating mwt LCM python bindings in submodule..." >> "$RUNNING_LOG"
    ( cd "$MWT_DIR" && "$REPO/.venv/bin/lcm-gen" -p --ppath . *.lcm ) >> "$RUNNING_LOG" 2>&1
fi
# Operator knobs from app_cfg.yaml -> CLI flags (single-file field tuning: deployment name,
# base path, frame rate, profile, video on/off, LCM log split size). Unset keys -> defaults.
CAM_ARGS=(); LCM_SPLIT_GB=""
eval "$("$VENV_PY" - "$REPO/$CONFIG" <<'PY'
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
print('CAM_ARGS=(' + ' '.join(shlex.quote(x) for x in out) + ')')
print('LCM_SPLIT_GB=' + shlex.quote(str(dep.get('lcm_split_gb', ''))))   # lcm_logger --max-size-gb
PY
)"
echo "camera CLI args from app_cfg: ${CAM_ARGS[*]}" >> "$RUNNING_LOG"

cd "$CAM_DIR"
# Belt-and-suspenders: the CSI GenTL transport fails if CUDA LD_* are inherited.
unset LD_PRELOAD LD_LIBRARY_PATH
# Point lcm_logger at app_cfg.yaml so its log path uses the SAME deployment.prefix/base_path
# as the camera (it reads deployment.* from the --config file) — single-file deployment name.
echo "starting lcm logger (log path from app_cfg deployment.prefix/base_path; split=${LCM_SPLIT_GB:-default} GB).." >> "$RUNNING_LOG"
./lcm_logger.sh --config "$REPO/$CONFIG" ${LCM_SPLIT_GB:+--max-size-gb "$LCM_SPLIT_GB"} >> "$RUNNING_LOG" 2>&1 &
PIDS+=($!)
echo "starting main.py camera driver ($CAM_DIR)..." >> "$RUNNING_LOG"
"$VENV_PY" main.py --verbose "${CAM_ARGS[@]}" >> "$RUNNING_LOG" 2>&1
