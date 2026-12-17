# Triton Deployable AI — Orin Setup Guide

Authoritative, repeatable setup for the `lrauv-backseat-triton` package on an
NVIDIA Jetson Orin. Written to survive re-installs on *different* Orins, so it
documents not just the commands but the **gotchas** that bite a fresh box.

Last validated: 2026-06-23 on `dsbi-orin32` (JetPack 5.1.2 / L4T 35.4.1). GPU
detection (`cuda:0`) and the **bioinsp-triton-cam submodule camera** are validated
end-to-end (camera → detection_node → backseat).

> **Recommended path:** the whole repo now runs from a single **uv venv (Python
> 3.8)** built by **`scripts/make_venv.sh`** — see **§9**. It covers backseat +
> detection (GPU) + camera in one environment. §§1–8 below document the older
> user-site setup, which still works and remains the fallback; the venv supersedes
> it. The one-time CUDA/cuDNN apt prereqs (§8.1) are still required either way.

---

## 1. Target environment

- **Jetson Orin**, L4T 35.4.1 / JetPack 5.1.2, `aarch64`.
- System `python3` = **3.8.10**, **externally managed (PEP 668)** — all installs
  go to the **user site** (`~/.local/lib/python3.8/site-packages`, scripts in
  `~/.local/bin`, which is on `PATH`). Always use `pip install --user`.
- `uv` may be present, but this repo is **deliberately not built around it**: the
  run scripts and the systemd service invoke **bare `python3`**, which reads the
  user site — *not* any virtualenv. Anything you install into a venv will be
  invisible to `run_bench_test.sh` and to the `backseat_app` service. Install to
  user site unless you are also prepared to repoint those scripts.

This package lives beside two sibling checkouts under the same parent dir:

```
~/software/
  triton-deployable-ai/         # this repo
    bioinsp-triton-cam/         # GIT SUBMODULE (camera driver) — see §3.0
    lcm_types/                  # provides the mwt LCM types
  lrauv-backseat-helper/        # SIBLING checkout: provides lrauv.LCM / supervisor / config
```

---

## 2. Quick start (TL;DR)

Run from the repo root. Steps are ordered; **do not skip the pip upgrade** (§3.2).

```bash
# 0a. clone WITH submodules — the camera is the bioinsp-triton-cam submodule (§3.0)
git clone --recurse-submodules <repo-url> triton-deployable-ai && cd triton-deployable-ai
#     already cloned plainly?  ->  git submodule update --init --recursive

# 0. system pip (one time per box)
sudo apt-get install -y python3-pip            # gives pip 20.0.2

# 1. upgrade pip FIRST — see gotcha G1
python3 -m pip install --user --upgrade "pip<25"   # -> pip 24.3.1

# 2. build toolchain into user site (system versions are too old — gotcha G2)
python3 -m pip install --user build "setuptools<76"
python3 -m pip install --user --upgrade packaging

# 3. dependency-bridge symlinks (gotcha G3) — pass HELPER explicitly if needed
HELPER="$HOME/software/lrauv-backseat-helper" bash scripts/link_lrauv_deps.sh

# 4. build + install the wheel (no-isolation — gotcha G4)
bash cleanup.sh
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LRAUV_BACKSEAT_TRITON=0.1.0 \
    python3 -m build --wheel --no-isolation
bash install.sh

# 5. (optional) detection ML stack for the real YOLO node (§5)
python3 -m pip install --user \
    "opencv-python==4.13.0.92" "torch==2.4.1" \
    "torchvision==0.19.1" "ultralytics==8.4.52"
```

Then verify with §6.

---

## 3. Detailed steps & gotchas

### 3.0 Camera submodule — **gotcha G0**
> **Public copy (bioinspirlab/deployable-ai):** the camera driver is vendored in at
> `bioinsp-triton-cam/` and `mwt-lcm-types` is a symlink to `lcm_types/`, so a plain
> `git clone` is enough and the submodule steps below do not apply.

The camera driver is the **`bioinsp-triton-cam` git submodule** at the repo root — it
replaces the old in-tree `camera/` copy (now removed). `scripts/run_sensors.sh`
(and `run_backseat_bioinsp.sh`) launch it; override `CAM_DIR=/path/to/triton` for a different checkout.
- **Clone with `--recurse-submodules`**, or run `git submodule update --init --recursive`
  after a plain clone — otherwise `bioinsp-triton-cam/` is empty and the sensor scripts fail.
- It has a **nested** submodule `mwt-lcm-types` (hence `--recursive`). That ships only `.lcm`
  files; the `mwt` python bindings are **generated** — `run_sensors.sh`/`run_backseat_bioinsp.sh`
  **auto-generate them** (`lcm-gen -p`, from the venv) if missing, so there's no manual step.
- The submodule tracks branch **`dsbi-orin32-bench`**, whose `triton/camera_config.yaml`
  carries this bench's camera serials (`05A427/05D94F/060719`) in `manta_republisher.camera_mapping`
  alongside the deployed vehicle's. A different vehicle needs its own serials added there.
- **Field-tunable camera knobs live in `backseat_app/config/app_cfg.yaml`, not the camera
  config** — so a deployment edits ONE file. `run_sensors.sh`/`run_backseat_bioinsp.sh` translate
  them into camera CLI flags: top-level `deployment:` (`prefix`, `base_path`) drives the camera's
  output dirs AND the LCM logger path (lcm_logger is pointed at app_cfg via `--config`), and
  `deployment.lcm_split_gb` sets the LCM-log rotation size (`--max-size-gb`); the
  `camera:` block (`frame_rate`, `profile`, `video_streaming`) sets capture rate, trigger mode
  (`profile: deployment` = hardware trigger for the vehicle, `testing` = free-run for the bench),
  and whether video is recorded (`video_streaming: true/false`). These flags are applied *before*
  the camera initializes (bioinsp `main.py` `pre_init_overrides`), so they actually reconfigure the hardware.
  The per-vehicle serial→L/C/R mapping stays in the submodule `camera_config.yaml`.

### 3.1 Bootstrap pip
```bash
sudo apt-get install -y python3-pip
```
- Gives **pip 20.0.2** (from 2020).
- **`python3-build` does NOT exist** in the JetPack apt repos — don't try to
  apt-install it; we get `build` from pip instead.

### 3.2 Upgrade pip — **gotcha G1 (the big one)**
```bash
python3 -m pip install --user --upgrade "pip<25"   # 24.3.1 is the last py3.8 pip
```
- **Why:** pip 20.0.2 predates **PEP 600** (perennial manylinux, added in pip
  20.3). Modern aarch64 wheels are tagged `manylinux_2_24`/`_2_28`, which 20.0.2
  cannot recognize. It silently **skips the wheel and tries to build from
  source** — e.g. `polars` (an `ultralytics` dependency) needs a Rust toolchain
  and the build dies on `ERROR: No matching distribution found for puccinialin`.
- After upgrading, `python3 -m pip` resolves to the user-site **pip 24.3.1**
  (user site shadows the system dist-packages pip), and the same wheels `uv`
  would use become installable.
- `pip<25` because **pip 25 drops Python 3.8**.

### 3.3 Build toolchain — **gotcha G2**
```bash
python3 -m pip install --user build "setuptools<76"
python3 -m pip install --user --upgrade packaging
```
- The **system** `setuptools 45.2.0` / `packaging 20.3` produce a junk
  `UNKNOWN-0.1.0` wheel and throw a `canonicalize_version` `TypeError`.
- `setuptools<76`: 76+ drops py3.8; <76 (we get **75.3.4**) still reads the
  PEP 621 `[project]` table (system 45.2.0 cannot).
- `packaging` upgraded (to **26.2**) for the `strip_trailing_zero` kwarg the
  build needs.

### 3.4 Dependency symlinks — **gotcha G3**
```bash
HELPER="$HOME/software/lrauv-backseat-helper" bash scripts/link_lrauv_deps.sh
```
Creates two git-ignored, machine-specific symlinks:
- `lrauv -> <helper checkout>` — **absolute target**, so it **dangles if you
  move/rename the repo or the helper**. Re-run this script after any such move.
- `mwt -> lcm_types/mwt` — relative, survives moves.

Both `$REPO` and `$REPO/lrauv` go on `PYTHONPATH` at runtime so the triton
code's `lrauv.*` imports *and* the helper's own top-level (`LCM`, `supervisor`,
`config`) imports all resolve.

### 3.5 Build + install — **gotcha G4**
```bash
bash cleanup.sh                       # rm -rf build/ dist/ *.egg-info/
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LRAUV_BACKSEAT_TRITON=0.1.0 \
    python3 -m build --wheel --no-isolation
bash install.sh
```
- `build.sh`/`cycle.sh` default to an **isolated** build (`python3 -m build`),
  which needs **`python3.8-venv`** — not installed on these Orins. Use
  **`--no-isolation`** (which is why we don't just run `./build.sh`).
- `SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LRAUV_BACKSEAT_TRITON=0.1.0` pins the
  version (no git tag needed).
- `install.sh` removes the stray `*.egg-info` first (otherwise pip sees the repo
  on `sys.path`, calls the package "already satisfied", and never installs the
  wheel or its console scripts), then `pip install --user --force-reinstall`.
- Installs pull `lcm`, `pyserial`, and upgrade `numpy` to **1.24.4**.
- Console scripts after install: `backseat_app`, `detection_node`,
  `virtual_sensor` (in `~/.local/bin`).

---

## 4. What survives a repo move/rename vs. what must be redone

| Item | Survives a path change? |
|------|--------------------------|
| All user-site installs (pip, build, setuptools, packaging, lcm, numpy, pyserial, the package + console scripts, detection stack) | **Yes** — they live in `~/.local`, independent of repo path |
| `mwt` symlink (relative target) | **Yes** |
| `lrauv` symlink (absolute target) | **No** — re-run `link_lrauv_deps.sh` (§3.4) |
| `ptvr_app_cmd` path in `app_cfg.yaml` | **No** — see §7 |

---

## 5. Detection ML stack (real YOLO node only)

Needed only when `detection_source: 'triton'` (the real detector). The
virtual-sensor and bench/sim paths work without it.

```bash
python3 -m pip install --user \
    "opencv-python==4.13.0.92" "torch==2.4.1" \
    "torchvision==0.19.1" "ultralytics==8.4.52"
```

- **Pin these versions.** The repo's `[detection]` extra (`opencv-python`,
  `ultralytics`) is unpinned and would resolve to whatever's latest, which can
  pull a different torch on aarch64/py3.8. The pins above are the set proven to
  work (they match the original `triton-detection` uv venv).
- Requires the **pip upgrade from §3.2** — otherwise `polars` (a transitive
  `ultralytics` dep) fails to build (gotcha G1).
- **torch is CPU-only** here (`torch.cuda.is_available() == False`). The plain PyPI
  aarch64 wheel has no CUDA. **GPU inference is the recommended path now** and is
  validated — use the unified venv (§9) or NVIDIA's Jetson torch wheels (§8); both run
  the detector on `cuda:0` at ~12–20 Hz.
- Model weights are not in this repository (they will be published on Hugging Face; see
  `weights/README.md`). `app_cfg.yaml` expects them at `weights/triton_v4/triton_v4.pt`.

---

## 6. Verification

```bash
# symlink resolves and exposes the helper's LCM package
ls -la lrauv && ls lrauv/LCM >/dev/null && echo "lrauv link OK"

# core app imports
PYTHONPATH="$(pwd):$(pwd)/lrauv" python3 -c "import lrauv, mwt, backseat_app.main; print('imports OK')"

# detection stack imports under bare python3 (if §5 was done)
python3 -c "import cv2, torch, torchvision, ultralytics; print('detection OK', torch.cuda.is_available())"

# no-hardware smoke test (virtual sensor + fake frontseat depth)
./scripts/run_bench_test.sh circle_hotspot --source virtual --depth-sim   # Ctrl-C to stop

# full path with the real detector (loads YOLO; needs §5)
./scripts/run_bench_test.sh circle_hotspot --source triton --depth-sim    # Ctrl-C to stop
```

A healthy full run logs e.g.
`Detection DetectionNode online: MANTA_LEFT -> PER_CLASS_COUNT on cpu (...)`.

`tools/sim_frontseat.py` (launched by `--depth-sim`) publishes simulated
depth/latitude/longitude as an `LrauvLcmMessage` on the `Universal` channel so
the backseat's data requests are satisfied without a real frontseat.

### Testing the detection node on recorded video

To exercise the **real YOLO detector** on footage (no camera/vehicle), feed it
video frames as `mwt/image_t` on `MANTA_LEFT` and watch the `PER_CLASS_COUNT`
output:

```bash
./scripts/run_detection_test.sh                  # 452k model, loops the default clip
./scripts/run_detection_test.sh --duration 180   # auto-stop and print a totals summary
./scripts/run_detection_test.sh --video /path/clip.mp4 --weights weights/triton_v4/triton_v4.pt
```

It wires `tools/video_republisher.py` (the camera stand-in) to a `detection_node`
and prints per-class counts live plus a totals summary on exit. Requires the
detection stack (§5). **Test clips are not committed here** — by default the
republisher looks for `*.mp4` in the sibling `~/software/triton-detection/test_data/`;
use `--video` to point elsewhere. Expect only ~0.2–0.7 Hz inference on CPU.

---

## 7. systemd service note

`scripts/backseat_app.service` hard-codes
`/home/dsbi/software/triton-deployable-ai` for `WorkingDirectory`/`ExecStart`,
and `app_cfg.yaml`'s `ptvr_app_cmd` points the sensor pipeline at
`<repo>/scripts/run_sensors.sh`. On a different Orin or a different install path,
**edit both** to match the actual repo location.

> **Deploying to the LRAUV vehicle?** See **`DEPLOY.md`** for the full vehicle runbook (the
> vehicle uses the same `dsbi` user + `/home/dsbi/software` paths, so the service/scripts need
> no edits — just the vehicle-mode `app_cfg.yaml` values + the `LrauvBackseat`↔`backseat_app`
> service switch).

---

## 8. GPU acceleration (CUDA PyTorch) — optional but recommended

§5 installs **CPU-only** torch (PyPI aarch64), which runs the detector at only
~0.2–0.7 Hz. Switching to NVIDIA's CUDA-enabled Jetson torch runs the same
`detection_node` on the GPU (`cuda:0`) with **no code change** — the node already
does `DEVICE = 'cuda:0' if torch.cuda.is_available() else 'cpu'`. Measured here:
**~12 Hz at default clocks, ~20 Hz with max clocks** (vs ~0.4 Hz CPU).

This swaps torch `2.4.1` (CPU) → `2.1.0` (NVIDIA CUDA). **`2.1.0` is the newest
torch NVIDIA ships for JetPack 5.1.2** (newer torch needs newer CUDA). ultralytics
needs only `torch>=1.8.0`, so the downgrade is fine.

### 8.1 CUDA toolkit + cuDNN + torch's runtime deps (sudo)
The stock image has the GPU driver but **no CUDA toolkit / cuDNN**. Install:
```bash
sudo apt-get update
sudo apt-get install -y cuda-toolkit-11-4 libcudnn8 \
    libopenblas-base libopenmpi-dev libomp-dev
```
`cuda-toolkit-11-4` (not just the runtime libs) is used because it sets up the
`/usr/local/cuda` symlink + linker paths torch needs, and provides `nvcc` for the
torchvision build below. `libopenblas/openmpi/omp` are linked by NVIDIA's torch at
import time.

### 8.2 NVIDIA CUDA torch (user site)
```bash
W=torch-2.1.0a0+41361538.nv23.06-cp38-cp38-linux_aarch64.whl
curl -L -o "/tmp/$W" "https://developer.download.nvidia.com/compute/redist/jp/v512/pytorch/$W"
python3 -m pip install --user --force-reinstall --no-deps "/tmp/$W"
```
(`v512` = JetPack 5.1.2. Keep the canonical wheel filename — pip rejects renamed wheels.)

### 8.3 torchvision 0.16.2 — **must build from source**
The PyPI `torchvision` aarch64 wheel is ABI-incompatible with NVIDIA's torch
(its C++ ops fail to load: `undefined symbol ... parseSchemaOrName`), so NMS — which
ultralytics needs — breaks. Build the matching `0.16.2` against this torch:
```bash
git clone --branch v0.16.2 --depth 1 https://github.com/pytorch/vision /tmp/torchvision-src
cd /tmp/torchvision-src
FORCE_CUDA=1 CUDA_HOME=/usr/local/cuda TORCH_CUDA_ARCH_LIST="8.7" MAX_JOBS=6 \
    python3 -m pip install --user --force-reinstall --no-build-isolation --no-deps .
```
`8.7` is the Orin GPU arch (sm_87). The compile takes ~10–20 min.

### 8.4 Verify
```bash
python3 -c "import torch,torchvision; from torchvision.ops import nms; \
import torch as t; b=t.tensor([[0,0,10,10.]]).cuda(); s=t.tensor([0.9]).cuda(); \
print('cuda',t.cuda.is_available(),'| gpu nms', nms(b,s,0.5).tolist())"
# detection node should now log '... on cuda:0' instead of 'on cpu':
PYTHONPATH="$(pwd):$(pwd)/lrauv" python3 backseat_app/detection/detection_node.py \
    -c backseat_app/config/app_cfg.yaml --weights weights/triton_v4/triton_v4.pt
```

### 8.5 Unthrottle the GPU — **the difference between 12 Hz and 20 Hz**
By default the Orin GPU is clock-throttled (~306 MHz of 930 MHz). Set the power
mode and lock max clocks:
```bash
sudo nvpmodel -m 0     # MAXN
sudo jetson_clocks     # pin GPU/CPU/EMC to max
```
**Gotcha:** `nvpmodel -m 0` *persists* across reboots, but **`jetson_clocks` does
NOT — re-run it after every boot** (e.g. add it to a boot service or the app's
start script).

### Faster still: TensorRT
For maximum throughput on Orin, export the YOLO `.pt` to a TensorRT `.engine`
(`yolo export format=engine half=True`) and load the engine — ultralytics runs it
through TensorRT on the GPU and it does **not** require CUDA torch. Needs the
`tensorrt` JetPack package (the full `nvidia-jetpack`), not installed by §8.1.

---

## 9. Unified venv (recommended) — `scripts/make_venv.sh`

Instead of the user-site setup (§§2–5, §8), build **one uv venv (Python 3.8)** at
the repo root that runs **all** modules — backseat_app, virtual_sensor,
detection_node, and the camera (the **bioinsp-triton-cam submodule** — see §3.0).
After the one-time CUDA/cuDNN apt prereqs (§8.1):

```bash
./scripts/make_venv.sh          # ~15 min (torchvision compiles); --fresh to rebuild
```

It performs, in order (order matters — see notes):
1. `uv venv --python 3.8 --system-site-packages .venv`
2. install the `lrauv-backseat-triton` package + backseat deps
3. install opencv-python + ultralytics
4. **overwrite** torch with the NVIDIA cp38 CUDA wheel (`--no-deps`)
5. build torchvision 0.16.2 from source against that torch
6. install vmbpy with `--ignore-requires-python`

### Why each non-obvious step
- **Python 3.8** — NVIDIA CUDA torch for JP5 is cp38-only (§8 constraint).
- **uv venv** — avoids the missing `python3.8-venv`/`ensurepip` apt package.
- **`--system-site-packages`** — the camera imports `gi`/GStreamer from the system
  (`python3-gi`); our pip installs shadow system packages. User-site is not inherited.
- **torch installed AFTER ultralytics** — ultralytics pulls a PyPI **CPU** torch;
  installing the NVIDIA wheel last overwrites it. (If you reinstall ultralytics
  later, re-run steps 4–5 or it silently reverts to CPU torch.)
- **vmbpy `--ignore-requires-python`** — its wheel declares `Requires-Python>=3.10`,
  but it is pure-Python/ctypes (`py3-none`) and runs fine on 3.8.

### Runtime environment the launchers set (and you need for manual runs)
```bash
export PYTHONPATH="$REPO:$REPO/lrauv"                       # lrauv/mwt bridge
export LD_PRELOAD=/lib/aarch64-linux-gnu/libGLdispatch.so.0  # cv2/ultralytics static-TLS fix
source /etc/profile.d/VimbaX_GenTL_Path_64bit.sh            # camera GenTL path
$REPO/.venv/bin/python ...
```
`scripts/run_sensors.sh`, `run_bench_test.sh`, `run_detection_test.sh`, and
`start_app.sh` already use `.venv/bin/python` and set these. `LD_PRELOAD` is
required in the venv or cv2 fails with `libGLdispatch.so.0: cannot allocate memory
in static TLS block`.

The user-site install (§§2–5) is left intact as a fallback.
