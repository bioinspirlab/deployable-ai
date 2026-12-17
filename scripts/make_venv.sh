#!/usr/bin/env bash
# =============================================================================
# Build the unified repo virtualenv (uv, Python 3.8) for ALL modules:
#   backseat_app / virtual_sensor / detection_node / camera
#
# Why Python 3.8: NVIDIA's CUDA PyTorch for JetPack 5.1.2 ships ONLY as cp38.
# Why uv: avoids the missing python3.8-venv/ensurepip apt package (no sudo).
# Why --system-site-packages: the camera needs gi/GStreamer (system python3-gi),
#   which is painful to pip-install; our pip installs shadow system packages.
#
# Prereqs (one-time, sudo) — see SETUP.md §8:
#   CUDA toolkit 11.4 + libcudnn8 + libopenblas-base/openmpi/omp installed.
#
# Idempotent-ish: pass --fresh to delete and rebuild .venv from scratch.
# =============================================================================
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
VENV="$REPO/.venv"

# Pinned artifacts
TORCH_WHL_NAME="torch-2.1.0a0+41361538.nv23.06-cp38-cp38-linux_aarch64.whl"
TORCH_URL="https://developer.download.nvidia.com/compute/redist/jp/v512/pytorch/$TORCH_WHL_NAME"
VMBPY_WHL="${VMBPY_WHL:-}"   # optional explicit path; otherwise auto-discovered at step 6
TV_VERSION="v0.16.2"

[ "${1:-}" = "--fresh" ] && { echo "[make_venv] removing existing .venv"; rm -rf "$VENV"; }

echo "[make_venv] 1/6 create venv (uv, py3.8, system-site-packages)"
uv venv --python 3.8 --system-site-packages "$VENV"
PY="$VENV/bin/python"

echo "[make_venv] 2/6 backseat package + deps (lcm, pyserial, numpy)"
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LRAUV_BACKSEAT_TRITON=0.1.0 \
  uv pip install --python "$PY" .

echo "[make_venv] 3/6 detection deps: opencv + ultralytics"
# NOTE: ultralytics pulls a PyPI CPU torch; we OVERWRITE it with the NVIDIA
# CUDA torch in the next step, so torch/torchvision must be installed LAST.
uv pip install --python "$PY" "opencv-python==4.13.0.92" "ultralytics==8.4.52"

echo "[make_venv] 4/6 NVIDIA CUDA torch (cp38) — overwrites the PyPI CPU torch"
TWHL="/tmp/$TORCH_WHL_NAME"
[ -f "$TWHL" ] || curl -fSL -o "$TWHL" "$TORCH_URL"
"$PY" -m pip install --no-deps --force-reinstall "$TWHL"

echo "[make_venv] 5/6 torchvision $TV_VERSION from source (CUDA, sm_87) against that torch"
SRC=/tmp/torchvision-src
[ -d "$SRC" ] || git clone --branch "$TV_VERSION" --depth 1 https://github.com/pytorch/vision "$SRC"
( cd "$SRC" && FORCE_CUDA=1 CUDA_HOME=/usr/local/cuda TORCH_CUDA_ARCH_LIST="8.7" MAX_JOBS=6 \
    "$PY" -m pip install --no-build-isolation --no-deps --force-reinstall . )

echo "[make_venv] 6/6 vmbpy (camera) — ships inside the VimbaX SDK (api/python/); declares"
echo "            Requires-Python>=3.10 but is pure-python/ctypes and runs on 3.8."
# Locate the vmbpy wheel: explicit $VMBPY_WHL, else the installed VimbaX SDK, else ~/Downloads.
# The version tracks the installed VimbaX (e.g. 2024-1 vs 2026-1) — never hardcode it.
if [ -z "$VMBPY_WHL" ] || [ ! -f "$VMBPY_WHL" ]; then
  VMBPY_WHL=""
  _vx_cti="${GENICAM_GENTL64_PATH#:}"; _vx_cti="${_vx_cti%%:*}"   # VimbaX cti dir from the GenTL path
  _vx_root="$(dirname "${_vx_cti:-/nonexistent}")"
  for g in "$_vx_root"/api/python/vmbpy*.whl \
           "$HOME"/software/VimbaX_*/api/python/vmbpy*.whl \
           /opt/VimbaX_*/api/python/vmbpy*.whl \
           "$HOME"/Downloads/vmbpy*.whl; do
    [ -f "$g" ] && { VMBPY_WHL="$g"; break; }
  done
fi
if [ -z "$VMBPY_WHL" ] || [ ! -f "$VMBPY_WHL" ]; then
  echo "[make_venv] ERROR: vmbpy wheel not found. Install VimbaX (it ships api/python/vmbpy*.whl)," >&2
  echo "            or set VMBPY_WHL=/path/to/vmbpy-*.whl and re-run." >&2
  exit 1
fi
echo "[make_venv]     using $VMBPY_WHL"
"$PY" -m pip install --ignore-requires-python --no-deps "$VMBPY_WHL"

echo
echo "[make_venv] verifying..."
. /etc/profile.d/VimbaX_GenTL_Path_64bit.sh 2>/dev/null || true
LD_PRELOAD=/lib/aarch64-linux-gnu/libGLdispatch.so.0 \
PYTHONPATH="$REPO:$REPO/lrauv" "$PY" - <<'PYEOF'
import torch, torchvision, cv2, ultralytics, vmbpy, lcm, numpy, gi
print("  torch", torch.__version__, "cuda", torch.cuda.is_available())
print("  torchvision", torchvision.__version__, "| cv2", cv2.__version__,
      "| ultralytics", ultralytics.__version__, "| vmbpy", vmbpy.__version__)
assert torch.cuda.is_available(), "CUDA not available!"
PYEOF

echo
echo "[make_venv] DONE. Runtime env the launchers must set:"
echo "  export PYTHONPATH=\"$REPO:$REPO/lrauv\""
echo "  export LD_PRELOAD=/lib/aarch64-linux-gnu/libGLdispatch.so.0   # cv2 static-TLS fix"
echo "  source /etc/profile.d/VimbaX_GenTL_Path_64bit.sh              # camera GenTL path"
echo "  use: $VENV/bin/python"
