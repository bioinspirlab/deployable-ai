# Triton LRAUV Adaptive Backseat

Adaptive-sampling backseat for the Triton LRAUV. It watches the vehicle's depth and a stream of biological detections, decides how the vehicle should sample, and feeds those decisions to the frontseat mission over LCM. Detection runs as a separate node (real YOLO on camera images, or a simulated sensor), so the adaptive "brain" stays decoupled from the sensor.

---

## 1. The four pieces

| Process | Lives in | Role | Config it reads |
|---|---|---|---|
| **Camera** | **`bioinsp-triton-cam/`** (vendored camera driver; run **separately**) | grabs frames, publishes images on `MANTA_*` (republished per-serial) | `bioinsp-triton-cam/triton/camera_config.yaml` |
| **Detector** | `backseat_app/detection/detection_node.py` | YOLO on images → per-class counts | **`backseat_app/config/app_cfg.yaml`** |
| **Backseat** | `backseat_app/main.py` (+ `processing.py`, `sampling_strategies/`) | depth + counts → guidance | **`backseat_app/config/app_cfg.yaml`** |
| **Frontseat** | the LRAUV vehicle (TethysL mission in `missions/`) | reads guidance, actuates | the mission `.tl` |


---

## 2. LCM data flow (overall)

Everything talks over one LCM multicast bus (`lcm_url` in `app_cfg.yaml`, default `udpm://239.255.76.67:7667` = Triton).

```mermaid
flowchart LR
    CAM["Camera<br/><i>(run separately)</i>"]
    DET["Detector<br/>detection_node.py"]
    BS["Backseat App<br/>main.py + strategy"]
    FS["Frontseat<br/>LRAUV mission (.tl)"]

    CAM -- "MANTA_LEFT<br/>(image_t)" --> DET
    DET -- "PER_CLASS_COUNT<br/>(per_class_count_t)" --> BS
    FS  -- "Universal / _<br/>depth, lat, lon" --> BS
    BS  -- "tethys_slate<br/>_.GoDown · _.YoYoMinDepth/Max<br/>_.speed_command · _.InYoyoCircle" --> FS
    FS  -- "bsd_command (shutdown)" --> BS

    classDef ext fill:#eee,stroke:#999,color:#333;
    class CAM,FS ext;
```

### Guidance variables the backseat publishes

| Slate var | Unit | Meaning | Sent by |
|---|---|---|---|
| `_.GoDown` | count | 1 = dive, 0 = climb (yo-yo flip) | adaptive_yoyo |
| `_.YoYoMinDepth` / `_.YoYoMaxDepth` | meter | yo-yo band top/bottom | - |
| `_.speed_command` | m/s | cruise speed | - |
| `_.InYoyoCircle` | count | 1 = circle the hotspot, 0 = transit | circle_hotspot |

Only what a strategy actually returns is published, so each mission sees just its own variables (e.g. adaptive_yoyo never emits `_.InYoyoCircle`).

---

## 3. Per-strategy flow

### adaptive_yoyo — peak-following yo-yo
The backseat owns the vertical flip: it smooths the signal and flips dive↔climb when the signal drops off the biological peak.

```mermaid
flowchart LR
    D["depth"] --> S
    C["counts"] --> S
    S["<b>AdaptiveYoyoStrategy</b><br/>median + MA filter<br/>flip at biological peak"]
    S -- "_.GoDown" --> M1["mission: Guidance:Pitch<br/>dive / climb"]
    S -- "_.YoYoMinDepth/Max<br/><i>(fixed band)</i>" --> M2["mission: DepthEnvelope"]
```
`missions/tritoncam_adaptive_yoyo.tl` reads `_.GoDown` to drive `Guidance:Pitch`.

### circle_hotspot — transit, then circle a hotspot
The backseat owns the horizontal decision and the depth band. It yo-yos the full band while transiting waypoints. After N high-signal profiles it raises `_.InYoyoCircle` and narrows the band around the peak depth. After M low-signal profiles it drops back to transit.

```mermaid
flowchart LR
    D["depth"] --> S
    C["counts"] --> S
    S["<b>CircleHotspotStrategy</b><br/>median + MA filter<br/>count high/low legs<br/>snapshot band at peak"]
    S -- "_.InYoyoCircle" --> M1["mission: Guidance:Point<br/>rudder → circle"]
    S -- "_.YoYoMinDepth/Max<br/><i>full transit / narrowed circle</i>" --> M2["mission: Guidance:YoYo<br/>within band"]
    S -- "_.speed_command" --> M3["mission: Guidance:SetSpeed"]
```

The transit ↔ circle decision is the heart of it:

```mermaid
stateDiagram-v2
    [*] --> Transit
    Transit --> Circle: N high-signal legs<br/>(peak ≥ signal_threshold)
    Circle --> Transit: M low-signal legs
    note right of Transit
        full-band yo-yo
        along the waypoints
        _.InYoyoCircle = 0
    end note
    note right of Circle
        band narrowed around peak
        + rudder (corkscrew)
        _.InYoyoCircle = 1
    end note
```

`missions/tritoncam_circle_hotspot.tl`: `Guidance:YoYo` does the vertical inside the backseat-supplied band. `Guidance:Point` adds the circle rudder while `_.InYoyoCircle >= 1`. The yo-yo itself is frontseat-driven.

### hockey_stop — fixed-depth transect, then hockey-stop + leg
For sparse targets: the vehicle transits the waypoints at the mission's `TransectDepth` until the summed target count exceeds `hockey_stop.detection_threshold`, then hockey-stops and runs a fixed-depth leg, resuming the transect after `leg_timeout_no_detection_sec` with no detection. `MinSearchDepth`/`MaxSearchDepth` are the search band around `TransectDepth`; the backseat also clamps the leg depth inside it.

The backseat has one search state, `TRANSECT`. The other states are `HOCKEY_STOP`, `LEG`, and `STOP_HOLD`. The depth does not change the state. The frontseat holds `TransectDepth` during the search, so the backseat does not command the vertical motion. Thus, the backseat does not send `_.GoDown` for hockey_stop. The mission does not read `_.GoDown`. The acoustic telemetry abbreviation of `TRANSECT` is `TR`.

The backseat sends `hockey_stop.transit_speed` as `_.speed_command` on each transect tick. The frontseat keeps the last speed that it gets, so the vehicle does not stay at the leg or stop speed.

`post_detection_pattern` sets the action after a detection: `straight` (0), `circle` (1), `spiral` (2), or `stop` (3). The frontseat sends the number in `_.bs_post_detection_pattern` (mission `BsPostDetectionPattern`, default 3). For `straight`, `circle`, and `spiral`, the vehicle reverses for `hockey_stop_duration_sec` with `hockey_stop_rudder`, then runs the leg. For `stop`, the vehicle reverses for `stop_brake_sec` with rudder 0. Then it holds speed 0 at the detection depth for `stop_hold_sec`. Then it continues the transect. For `rearm_holdoff_sec` after that, the backseat ignores detections. For `stop`, the backseat also sends `_.RudderCommand` 0 during the transect. Thus, the rudder of the mission is 0 before the stop starts. For all patterns, the backseat ignores detections for `arm_delay_sec` after it starts and after each return to the transect. Thus, the frontseat gets the transect values before `_.InLeg` changes to 1. These keys are in the YAML only. The mission does not set them.

```mermaid
flowchart LR
    D["depth"] --> S
    C["counts"] --> S
    S["<b>HockeyStopStrategy</b><br/>count > threshold →<br/>hockey stop → leg"]
    S -- "_.InLeg / _.LegDepth / _.RudderCommand<br/><i>InLeg 1 during stop, leg, hold</i>" --> M2["mission: Leg aggregate<br/>(hold LegDepth + Guidance:Point)"]
    S -- "_.speed_command<br/><i>-1 stop / leg_speed / 0 hold / transit_speed</i>" --> M3["mission: Guidance:SetSpeed"]
```

`missions/tritoncam_hockey_stop.tl` reads `_.InLeg` and `_.LegDepth`. When `_.InLeg` is 1 or more, the mission stops the transect depth hold and runs the `Leg` aggregate. `Leg` holds `_.LegDepth` and applies `Guidance:Point` with the rudder from `_.RudderCommand`. The mission sets the speed from `_.speed_command`. The backseat sets `_.InLeg` to 1 during the hockey stop, the leg, and the stop hold. It sets `_.InLeg` to 0 during the transect. During the transect, the backseat also sends the current depth (clamped to the band) as `_.LegDepth`, so `LegDepth` is correct when the `Leg` aggregate starts.

During the transect, the backseat also sends the rudder that the next stop starts with as `_.RudderCommand`: 0 for `stop`, else `hockey_stop_rudder`. Thus, `LegRudder` is correct when the `Leg` aggregate starts. Only `Leg` applies `LegRudder`, so the vehicle goes straight during the transect.

In the per-dive CSV (schema 2 and later), the `rudder_preset` column holds this pre-set rudder. When `in_leg` is 0, the CSV writes `_.RudderCommand` in `rudder_preset` and leaves `rudder_cmd` blank. When `in_leg` is 1, the CSV writes `_.RudderCommand` in `rudder_cmd` and leaves `rudder_preset` blank. For hockey_stop, the `go_down` column is blank. For the other strategies, `rudder_preset` is blank and `rudder_cmd` holds `_.RudderCommand`. From schema 3, each tick row also has a `counts` column. It holds the detections of every class since the previous tick, as `name:count|name:count`.

### expanding_donut — circle-hotspot trigger, expanding-spiral pattern
Trigger/exit mirror `circle_hotspot` (consecutive high-signal profiles → circle; low-signal profiles or `max_spiral_minutes` → transit), but while circling the backseat decays `_.RudderCommand` from `rudder_start` (tight ring) to `rudder_end` (wide ring) over `spiral_growth_minutes`, so `missions/tritoncam_expanding_donut.tl` (`Guidance:Point` with `forceUpdate` re-reads the rudder every tick) traces an expanding spiral around the hotspot while yo-yoing in the narrowed band.

### planktivore fallback
Independently of the strategies, when `detection.publish_status: true` the detector also writes a rolling detection rate + frame count to the slate every `status_interval_s` (1 s in `app_cfg.yaml`). The rate is the mean target rate over that window. The unit is count/s:

```mermaid
flowchart LR
    DET["Detector"] -- "every status_interval_s<br/>(tethys_slate)" --> SL["_.planktivore_LM_AvgRois <i>(rate)</i><br/>_.planktivore_LM_FrameCount"]
    SL --> FSM["Frontseat sci2-style<br/>Science mission"]
    DET -. "NOT consumed by" .-> BSS["backseat strategies"]

    classDef ext fill:#eee,stroke:#999,color:#333;
    class FSM ext;
```
This is a fallback for a frontseat sci2-style Science mission that reads `planktivore_LM_AvgRois` directly. The backseat strategies above do not consume it. It is seperate so the detector can also feed a classic frontseat-driven mission.

---

## 4. Running it

All launchers read the LCM bus and (where relevant) the strategy from `app_cfg.yaml`. Strategy can be overridden: `adaptive_yoyo | circle_hotspot`.

### Where the detection signal comes from

The backseat always consumes the same thing (`PER_CLASS_COUNT`) but those counts can be produced three ways:

```mermaid
flowchart LR
    CAM["Real camera"] -- MANTA_LEFT --> DET1["Detector<br/>(YOLO)"]
    LOG["LCM log replay"] -- MANTA_LEFT --> DET2["Detector<br/>(YOLO)"]
    VS["Virtual sensor<br/>depth → counts<br/>(no images)"]
    DET1 --> PCC["PER_CLASS_COUNT"]
    DET2 --> PCC
    VS --> PCC
    PCC --> BS["Backseat strategy"]
```

| Source | Who produces the counts | Exercises | Use when |
|---|---|---|---|
| **Real camera** | camera → `MANTA_LEFT` → detector (YOLO) | camera + detector + backseat | on the vehicle / bench with hardware |
| **LCM log replay** | recorded `MANTA_LEFT` frames → detector (YOLO) | detector + backseat | repeatable test of the real detector, no camera |
| **Virtual sensor** | depth → simulated counts | backseat | sim / tuning a strategy, detector out of the loop |

**About the virtual sensor** (`backseat_app/virtual_sensor/`): instead of running YOLO, it turns the vehicle's current depth into realistic per-class counts from MBARI effort-normalized depth–frequency tables, with Poisson noise.

### a) Real vehicle (camera + detector + backseat) — `scripts/run_triton.sh`
```bash
./scripts/run_triton.sh                 # strategy from app_cfg.yaml
./scripts/run_triton.sh circle_hotspot  # override strategy
```
Starts backseat + (via `ptvr_app_cmd` → `run_sensors.sh`) the detector + camera with
the hardware env. The camera is the vendored **bioinsp-triton-cam** driver (override `CAM_DIR`
to point at a different camera checkout). The detector subscribes to
`detection.cam_channel` in `app_cfg.yaml` — currently **`MANTA_CENTER`** (on this bench
that's serial `05D94F`; `MANTA_LEFT`/`05A427` does not stream).

**Field-tunable camera settings are in `app_cfg.yaml` (one file)**: top-level `deployment:`
(`prefix`, `base_path`, `lcm_split_gb`) sets the camera output dirs *and* the LCM-log dir (and its
rotation size), and `camera:`
(`frame_rate`, `profile`, `video_streaming`) sets capture rate, trigger (`deployment` = hardware
trigger, `testing` = free-run), and video recording on/off. `run_sensors.sh` passes these as CLI
flags that bioinsp `main.py` applies *before* camera init. The per-vehicle serial→L/C/R map stays
in `bioinsp-triton-cam/triton/camera_config.yaml`.

### a′) Bench harnesses (this repo's backseat against various sensor sources)
```bash
./scripts/run_backseat_bioinsp.sh adaptive_yoyo --sim   # camera + detection_node + backseat (+sim depth)
./scripts/run_backseat_deployed.sh adaptive_yoyo --sim  # deployed triton-detection sensors + this backseat
./scripts/run_backseat_video.sh      adaptive_yoyo      # recorded video → deployed single_cam_detection → backseat (no camera)
./scripts/run_backseat_video_node.sh adaptive_yoyo      # recorded video → THIS repo's detection_node → backseat (no camera)
```
All add `--sim` to drive bench depth via `tools/sim_frontseat.py` and tear the whole tree down on exit.

### b) Full simulation (Gazebo + frontseat + backseat + virtual sensor) — `scripts/run_sim_triton.sh`
```bash
./scripts/run_sim_triton.sh circle_hotspot triton
```
Closed loop in the `sandbox` Gazebo container; uses the virtual sensor.

### c) Bench test (detector + backseat) — `scripts/run_bench_test.sh`
Three ways to feed it:

```bash
# 1) Replay a recorded LCM log of camera images (MANTA_LEFT)
./scripts/run_bench_test.sh circle_hotspot --play /path/to/images.lcmlog
#    YOLO runs on the replayed frames -> PER_CLASS_COUNT -> backseat.
#    Depth comes from the log's slate if it was recorded, otherwise add --depth-sim.

# 2) Live camera run separately (real hardware)
./scripts/run_bench_test.sh circle_hotspot

# 3) Virtual sensor instead of the detector 
./scripts/run_bench_test.sh circle_hotspot --source virtual --depth-sim
```

### Bench test with a replayed dive — `tools/nc4_to_replay.py`, `tools/sim_frontseat.py --replay`
The replay sends recorded depth, position, rudder angle and elevator angle on `Universal`.
Use it to test the backseat and the per-dive CSV with real vehicle data.

1. Extract a window from the vehicle `.nc4` log on the dev box. This step needs `h5py` and `numpy`.
   ```bash
   python3 tools/nc4_to_replay.py LOG.nc4 -o replay.csv --rate 2 \
       --start 2026-11-06T01:14:00Z --end 2026-11-06T01:29:00Z
   ```
   You can use `--start-offset S` and `--duration S` in place of `--start` and `--end`.
   `--duration 0` writes one row.
   The CSV holds the last sample at or before each row time.
   Latitude and longitude are in degrees. Rudder and elevator angles are in radians.
   A window that does not overlap the depth samples is an error.
2. Set an isolated LCM bus. Do not use the vehicle bus `239.255.76.67:7667`.
   ```bash
   export LCM_DEFAULT_URL='udpm://239.255.76.99:7999?ttl=0'
   ```
   You can also give the bus with `--lcm-url URL`. The replay refuses to start if the URL is not set or if it is the vehicle bus.
   Write the URL as `udpm://A.B.C.D:PORT` with decimal numbers and no leading zeros. The replay refuses other forms (for example hex or octal), because LCM can read them as the vehicle bus.
3. Set `lcm_url` in a copy of `app_cfg.yaml` to the same bus. Start the backseat with that copy.
4. Start the replay.
   ```bash
   PYTHONPATH="$PWD:$PWD/lrauv" python3 tools/sim_frontseat.py --replay replay.csv --speed 1
   ```
   `--start-offset S` and `--duration S` cut the window. `--duration 0` sends one row.
   By default, each message has the recorded time. Use `--timestamps wall` to send the current time.
   The replay stops at the end of the window with exit code 0. Push Ctrl-C to stop it before the end (exit code 130).
5. Use `--speed 1` for a correct strategy run.
   The backseat limits strategy ticks by wall time (`strategy_tick_hz`, default `publish_rate_hz` = 1 Hz).
   At `--speed 10`, the backseat uses only about one row in each 10 s of recorded time. Its strategy clock then jumps.
   For a fast smoke test, set `strategy_tick_hz` to speed x `publish_rate_hz` in the config copy (for example 10 at `--speed 10`).
   The per-dive CSV rows then follow the replay rate.


### Watch the flow (any mode) — `tools/lcm_monitor.py`
```bash
LCM_DEFAULT_URL='udpm://239.255.76.67:7667?ttl=1' PYTHONPATH=$(pwd) python3 tools/lcm_monitor.py
```

### Mission report card — `backseat_app/report_card.py`, `scripts/report_card.service`
The `report_card` service makes a small mission summary from the per-dive CSV: `report_card/latest.png` and `report_card/latest.txt`.
`latest.*` is the card of the last real dive (deeper than 10 m); a surface session gets only its own `dive_<UTC time>` card.
The card shows the detections of all species, the triggers, the behaviours, and a depth plot.
It is its own systemd service. It reads only the CSV. The backseat does not depend on it.
Operators get the two files over the cell link with `rsync`. See DEPLOY.md §7.

---

## 5. Layout

```
backseat_app/
  main.py                 entry point: validation, monitors, strategy, sensor launch
  processing.py           routes counts/depth into the strategy, publishes guidance
  report_card.py          mission report card (PNG + text) from a dive CSV
  report_card_watcher.py  the report_card service: renders the card when the CSV changes
  validation.py           pre-deploy config validation + startup syslog
  sampling_strategies/    adaptive_yoyo.py, circle_hotspot.py, hockey_stop.py, expanding_donut.py, ...
  platform/               deployment parity with the frame-counts backseat:
    triton_control.py       camera serial control (framerate/flash/boost/trigger)
    monitors.py             detection-health + env-safety + log-rate FAULT/IMPORTANT
  detection/detection_node.py    YOLO detector (real camera)
  virtual_sensor/         simulated depth-based sensor (no camera)
  config/app_cfg.yaml     shared backseat + detector + platform config
missions/                 TethysL missions (tritoncam_*.tl, as in lrauv-mission Engineering/)
bioinsp-triton-cam/       camera driver — GIT SUBMODULE (source of truth) + triton/camera_config.yaml
scripts/                  deploy: start_app.sh, run_sensors.sh, backseat_app.service
                          report card: report_card.service, install_report_card_service.sh
                          bench/sim: run_triton.sh, run_sim_triton.sh, run_bench_test.sh,
                          run_backseat_bioinsp.sh, run_backseat_deployed.sh, run_backseat_video.sh
tools/                    lcm_monitor.py, sim_frontseat.py, ...
```

## 6. Drop-in replacement for the original (frame-counts) backseat

This app can replace the `lrauv-backseat-helper @ dev/triton-cam/frame-counts` backseat on the vehicle, activated the same way and switchable with one variable. It does everything that app does plus adaptive guidance.

**What was absorbed from frame-counts** (copied so this app is self-contained):

| Capability | Where it lives here | Config flag |
|---|---|---|
| Launch camera+detector pipeline | `main.py` (`os.system(ptvr_app_cmd)`) | `ptvr_app_cmd` |
| Camera serial control (framerate/flash/boost/trigger) | `platform/triton_control.py` | `camera_serial_control` |
| Detection health (IMPORTANT/N frames, **FAULT on stall**) | `platform/monitors.py` | always on (`detection_*`) |
| Case env safety (humidity → FAULT) | `platform/monitors.py` | `env_monitoring` |
| Sensor log-rate watchdog | `platform/monitors.py` | `log_rate_monitoring` |
| Heartbeat / shutdown / syslog / data-request | inherited `Supervisor` | — |
| Adaptive sampling (smoothing + strategy → guidance) | `sampling_strategies/` | `active_strategy` |

All platform flags default OFF so bench/sim stays clean. Turn them ON for thevehicle. On the Triton also set `lcm_url` to the vehicle bus (`udpm://239.255.76.67:7667`) and `ptvr_app_cmd` to a sensor-only launcher: `scripts/run_sensors.sh &` (bioinsp-triton-cam camera + `detection_node`)

**Startup chain**:

```
systemd backseat_app.service 
    → scripts/start_app.sh (multicast route + screen)
        → backseat_app/main.py  (adaptive + health + camera-serial)
             → ptvr_app_cmd → scripts/run_sensors.sh  (camera + detector)
```

**Switching old ↔ new** (both have their own systemd service and only one runs at a time because `backseat_app.service` sets
`Conflicts=LrauvBackseat.service`)

```bash
sudo systemctl enable --now backseat_app.service   # adaptive app (stops the original)
sudo systemctl enable --now LrauvBackseat.service   # original frame-counts app 
```