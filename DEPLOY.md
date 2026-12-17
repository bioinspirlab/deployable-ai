# Deploying the Adaptive Backseat to the LRAUV Vehicle

Installs this repo's adaptive backseat on the **vehicle** Orin, replacing the passive
`lrauv-backseat-helper` backseat. The vehicle uses the **same user (`dsbi`) and paths
(`/home/dsbi/software/…`)** as the bench, so the scripts/service need **no path edits** — only a
handful of vehicle-mode values in one config file.

Run everything below **on the vehicle Orin, as `dsbi`**. (Bench setup details: see `SETUP.md`.)

## 0. Prerequisites
- One-time CUDA/cuDNN apt prereqs — see `SETUP.md` §8.1 (if not already installed).
- Network access to GitHub. The camera driver (`bioinsp-triton-cam/`) and its LCM types are
  included in this repository; no other repositories are needed.
- The strobe/trigger board wired (required for `camera.profile: deployment`).

## 1. Get the code
```bash
cd /home/dsbi/software
git clone https://github.com/bioinspirlab/deployable-ai.git triton-deployable-ai
cd triton-deployable-ai
```
The camera driver is included at `bioinsp-triton-cam/`; its `mwt-lcm-types` is a symlink to
this repo's `lcm_types/`. The camera driver's `camera_config.yaml` already maps the Triton-56 cameras (`0625C2/067ED4/0625C3` →
LEFT/CENTER/RIGHT) and defines the `deployment` (hardware-trigger) and `testing` (free-run) profiles.

## 2. Link the helper bridge (REQUIRED — git-ignored, not in the clone)
```bash
bash scripts/link_lrauv_deps.sh          # creates: lrauv -> ../lrauv-backseat-helper, mwt -> lcm_types/mwt
#   helper elsewhere?  HELPER=/path/to/lrauv-backseat-helper bash scripts/link_lrauv_deps.sh
```
Without this, `backseat_app/main.py` fails with `ModuleNotFoundError: No module named 'lrauv'`.
The vehicle already has `lrauv-backseat-helper` (it runs the original `LrauvBackseat`); this just
points the `lrauv` symlink at it. The symlinks are machine-specific, so they must be re-created
on every fresh clone / repo move.

## 3. Build the unified venv
```bash
./scripts/make_venv.sh          # ~15 min (torchvision compiles)
```
One py3.8 venv runs all modules (backseat + detector + camera). It auto-discovers the `vmbpy`
wheel from the installed VimbaX SDK (`api/python/vmbpy*.whl`); override with
`VMBPY_WHL=/path/to/vmbpy-*.whl` if needed. `run_sensors.sh` auto-generates the camera's `mwt`
LCM python bindings on first run if missing.

## 4. Set vehicle-mode values — ONE file: `backseat_app/config/app_cfg.yaml`
```yaml
deployment:
  prefix: 'Triton_56'                    # vehicle name -> camera output dirs AND lcm log dir
  base_path: '/mnt/nvmeData/TritonCam'
  lcm_split_gb: 20                       # rotate the LCM log every N GB (unset = 20 GB default)

camera:
  frame_rate: 10.0
  profile: 'deployment'                  # hardware trigger (vehicle has the strobe board)
  video_streaming: true                  # record video to disk

camera_serial_control: true              # open /dev/ttyTHS0; set framerate/flash; boost+trigger enable
triton_serial_port: '/dev/ttyTHS0'
triton_framerate: 10
triton_flash_duration: 500

designated_host: '<vehicle-hostname>'    # MUST match `hostname` so the shutdown sequence arms
env_monitoring: true                     # platform monitors ON for the vehicle
log_rate_monitoring: true
```
- `ptvr_app_cmd` is already `/home/dsbi/software/triton-deployable-ai/scripts/run_sensors.sh &` — correct.
- `lcm_url` is already the Triton bus (`udpm://239.255.76.67:7667?ttl=1`).
- Set `target_priorities` to the species the deployed model emits.
- If the vehicle's cameras are NOT `0625C2/067ED4/0625C3`, add them to
  `bioinsp-triton-cam/triton/camera_config.yaml` → `manta_republisher.camera_mapping`.

## 5. Install + switch the systemd service
```bash
sudo cp scripts/backseat_app.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl disable --now LrauvBackseat.service     # stop the old passive backseat
sudo systemctl enable  --now backseat_app.service      # start the adaptive one
```
`backseat_app.service` already has `WorkingDirectory`/`ExecStart=/home/dsbi/software/triton-deployable-ai/…`
and `User=dsbi` (correct for the vehicle), and `Conflicts=LrauvBackseat.service` (so starting it also
stops the old one). It sleeps 30 s, then `start_app.sh` adds the `mgbe1` multicast route and launches
the backseat in a `backseat-adaptive` screen session.

## 6. Verify
```bash
screen -ls                                      # backseat-adaptive present
tail -n 50 /home/dsbi/software/triton-deployable-ai/bs.log   # "BackseatApp initialized"
tail -F /home/dsbi/software/triton-deployable-ai/cam.log         # camera + lcm_logger
tail -F /home/dsbi/software/triton-deployable-ai/detection.log   # detector
tail -F /home/dsbi/software/triton-deployable-ai/dive.csv        # per-dive CSV (rows start at the mission latch)
```

Each backseat start writes a new `bs_logs/bs_<UTC time>.log`. `bs.log` is a link to the newest one. Each sensor start writes a new `cam_logs/cam_<UTC time>.log` and a new `detection_logs/detection_<UTC time>.log`. `cam.log` and `detection.log` are links to the newest ones. After a restart, `tail -F` follows the link to the newest file.

Each backseat start writes a new `dive_logs/dive_<UTC time>.csv`, and `dive.csv` is a link to the newest one; to plot it, run `python3 tools/plot_dive_csv.py dive.csv`. In virtual-sensor mode, the CSV has no detection rows.

Expect:
- `camera CLI args from app_cfg: … --profile deployment --video-streaming on`
- `lcm_logger … Log dir: /mnt/nvmeData/TritonCam/Triton_56_lcm_logs` (a growing `.lcmlog`)
- `Pre-init: setting active profile to 'deployment'`, camera `trigger_mode On`, `STARTED SUCCESSFULLY`
- `MANTA_*` + `PER_CLASS_COUNT` on the bus; backseat logs `Depth | Count | State` reacting to the
  **real frontseat** depth; guidance on `tethys_slate`.
- `systemctl status backseat_app` active, `LrauvBackseat` inactive; no `GenTLUnspecified` (no double camera open).

## 7. Mission report card (its own service)
The report card is a summary of the mission for operators. It is one PNG and one short text file.
It shows the detections of all species, the triggers and the behaviours that ran.
The `report_card` service makes the card from the dive CSV. It does not use LCM.
The backseat does not start it, wait for it, or know about it. If the service stops or fails, the backseat continues.

Install and start the service (one time):
```bash
cd /home/dsbi/software/triton-deployable-ai
./scripts/install_report_card_service.sh
```
The script copies `scripts/report_card.service` to `/etc/systemd/system/`, reloads systemd, and enables and starts the service.
It does not change `backseat_app.service`.

Check the service:
```bash
systemctl status report_card                 # active (running)
journalctl -u report_card -f                 # one line per render: time, reason, status, result
ls -l /home/dsbi/software/triton-deployable-ai/report_card/
```

Files (in `report_card/`; set `report_card.dir` in `app_cfg.yaml` to change it):
- `latest.png` and `latest.txt`: the card of the last mission. The text names its dive CSV on the `Log file:` line.
- `dive_<UTC time>.png` and `dive_<UTC time>.txt`: one card for each dive CSV, also for older missions. The service keeps the newest 200.

Only a real dive changes `latest.*`. A real dive is a dive CSV in which the vehicle was deeper than 10 m for at least 30 s.
A surface session (for example, a `run_backseat_on_surface_*` mission) gets its own `dive_<UTC time>` card.
It does not replace `latest.*`. When a new mission becomes a real dive, its card becomes `latest.*`.
The service does not use the Jetson clock to make these decisions. A wrong clock after a cold start does not change which card is `latest.*`.
If the backseat crashes or restarts during a mission, the mission is in two dive CSVs.
Then `latest.*` shows the part after the restart. The part before the restart is in its own `dive_<UTC time>` card.

When the card refreshes:
- Every 10 minutes, if the dive CSV grew (`report_card.interval_s`).
- 60 s after each triggered behaviour ends.
- Once at each surfacing: depth less than 2 m (`report_card.surface_depth_m`) for 30 s, after the vehicle was deeper than 10 m.
- When the backseat starts a new dive CSV: the card of the old CSV is marked FINAL.
- When the service stops (for example, at `shutdown`): the card is marked FINAL.
- When the service starts: each of the 3 newest dive CSVs, and the CSV that `dive.csv` points to, gets a FINAL card if it has none.
  This card is marked "FINAL (completed after restart)".
- When a dive CSV grows after its FINAL card (the service restarted during a mission): the card is IN PROGRESS again.

The card says IN PROGRESS until it is FINAL.
"FINAL" means that the service wrote the card when it stopped.
"FINAL (completed after restart)" means that the backseat went off before the last card, for example at the end of the mission.
The service then made the card from the complete dive CSV at the next start. This is normal.
Each file is written to a temporary file first and then renamed. A power cut does not leave a broken file.
A render that takes more than 120 s is stopped (`report_card.timeout_s`). The next render tries again.
At a stop, the service writes one FINAL card in at most 25 s. A stop (and so a shutdown) can take up to about 30 s longer because of this card.

Get the card after a mission:
1. At the surface, start the backseat with a `run_backseat_on_surface_*` mission.
2. Wait until `systemctl status report_card` shows the service as active (approximately 1 min after the Jetson starts).
   If you can log in, wait for `render done (startup finalize)` in `journalctl -u report_card`.
3. On shore, copy the card over the cell link. The link drops often, so the loop tries again after a network error.
   It stops on other errors:
```bash
mkdir -p ~/triton_cards
D=/home/dsbi/software/triton-deployable-ai/report_card
while true; do
  rsync -av --partial-dir=.rsync-partial --timeout=30 \
      triton-cell-bs:$D/latest.png triton-cell-bs:$D/latest.txt ~/triton_cards/
  rc=$?
  case $rc in
    0) echo "card copied"; break ;;
    10|12|30|35|255) echo "link dropped (rsync exit $rc); try again in 10 s"; sleep 10 ;;
    23) echo "no card on the vehicle (rsync exit 23): no real dive has made a card yet"; break ;;
    *) echo "rsync failed (exit $rc); stopped"; break ;;
  esac
done
```
4. Read the first line of `~/triton_cards/latest.txt`. It must say FINAL.
   If it says IN PROGRESS, the service has not finished the card yet. Wait 1 min and copy again.
5. Open `~/triton_cards/latest.png`. Make sure that the `Log file:` line of `latest.txt` names the mission, not the surface session.

The two files are approximately 100 KB in total.
rsync writes each file to `.rsync-partial/` first and replaces the old file only when the copy is complete.
A dropped link does not leave a broken card on shore. The next try continues the partial file.
Do not use `--append` or `--append-verify`. They do not copy a card that is the same size or larger on shore, and they write into the old file.
To get the card of an older mission, copy `dive_<UTC time>.png` and `dive_<UTC time>.txt` from the same folder.

To stop the cards, set `report_card.enabled: false` and restart the service (`sudo systemctl restart report_card`).
The service then stays idle. To remove it: `sudo systemctl disable --now report_card`.

To make a card by hand (for example, on shore from a copied CSV):
```bash
.venv/bin/python -m backseat_app.report_card dive_logs/dive_<UTC time>.csv -o /tmp/card --final
```

## First boot off-water
Set `camera.profile: testing` (free-run) for the first boot to confirm the pipeline without a trigger
signal (the camera won't produce frames in `deployment`/triggered mode with no strobe). Switch to
`deployment` once the strobe wiring is confirmed.

## In-water actuation test (no detector)
Confirm the backseat's guidance actuates the vehicle without the camera/detector.
Runs the backseat + a repeatable simulated-detection scenario on the real bus;
the real frontseat supplies depth. Each injected step is announced on `tethys_syslog`
at `IMPORTANT` ("INJECT[...] — EXPECT: ..."). Load the frontseat mission and be ready
to abort — this moves the vehicle.

    ./scripts/run_backseat_scenario.sh adaptive_yoyo     # elevator (dive/climb)
    ./scripts/run_backseat_scenario.sh circle_hotspot    # rudder (circle) + elevator
    ./scripts/run_backseat_scenario.sh hockey_stop       # rudder (hockey-stop legs)
    ./scripts/run_backseat_scenario.sh expanding_donut   # rudder (expanding spiral)

Correlate each IMPORTANT brief with the observed rudder/elevator response.
The backseat's guidance (`_.GoDown` / `_.YoYoMinDepth` / `_.YoYoMaxDepth` /
`_.InYoyoCircle`) publishes on **`tethys_slate`** (not `bsd_command`, which the
backseat only listens on) — watch it with `tools/lcm_monitor.py`.
Override the timeline with `--scenario FILE.yaml` (e.g.
`backseat_app/config/scenario_bench_quick.yaml`, short steps for a bench check);
`--once` plays it a single time.

## Stop the strobes / trigger (e.g. during data download or bench handling)
The backseat arms boost+trigger on startup. The controller stays latched ON after a hard
reboot/kill (the clean-shutdown `trigdisable` is skipped), so the strobes keep firing even
with no frontseat. To stop them (no frontseat/picocom needed):
```bash
./scripts/trig_disable.sh        # stops the backseat to free /dev/ttyTHS0, then sends trigdisable+boostdisable
```
To keep them from auto-arming on every boot while you're handling the vehicle:
`sudo systemctl disable backseat_app.service` (re-`enable --now` when deploying), or set
`camera_serial_control: false` in `app_cfg.yaml`.

## Roll back to the original backseat
```bash
sudo systemctl disable --now backseat_app.service
sudo systemctl enable  --now LrauvBackseat.service
```

## Handy
- `screen -r backseat-adaptive` — attach to the live backseat session (Ctrl-A D to detach).
- Field tuning is one file: edit `app_cfg.yaml` (deployment name / frame rate / profile / video / LCM-split
  on-off / target species), check it with `check_app_config`, then restart `backseat_app.service`.
- `check_app_config` checks `backseat_app/config/app_cfg.yaml` against the committed version (HEAD).
  Run it after every edit, before the restart. It prints `OK` (exit 0) or `FAIL` (exit 1). On `FAIL`:
  - Each problem gives `file:line:` and shows that line. For a misspelled name, it says "did you mean …".
  - When the fix is certain, it prints a `fix:` sed command. The command puts back the committed line (a
    whitespace-only edit, or a bad value). Read it before you run it.
  - The last line is a `git checkout` command. It undoes all edits to the file.

  It finds:
  - YAML errors (tabs, bad indents, a missing space after `:`, unclosed quotes), with the line number;
  - duplicate keys;
  - missing, new or misspelled keys;
  - a value of a different type (for example `960x`);
  - target and `class_conf` names that are not model classes;
  - a `conf` or `class_conf` value outside (0, 1].

  It does not check other values (depths, speeds). A different file or ref: `check_app_config <file> [ref]`.
  Set up the alias once per vehicle:
  ```bash
  echo "alias check_app_config='~/software/triton-deployable-ai/.venv/bin/python ~/software/triton-deployable-ai/scripts/check_cfg.py'" >> ~/.bashrc
  ```

- Get the mission report card (PNG + text) on your own computer, not on the vehicle. Use
  `scripts/get_report_card.sh`. It needs only ssh and tar, and the ssh alias `triton-bs` (MBARI network) or `triton-cell-bs` (cell)
  in your `~/.ssh/config`. Copy the script anywhere on your Linux or macOS computer.
  ```bash
  get_report_card.sh                          # latest card, via triton-bs
  get_report_card.sh triton-cell-bs list      # list the cards on the vehicle, newest first
  get_report_card.sh triton-cell-bs dive_20261125T231936Z
  ```
  Files go to `~/report_cards/<host>/` (set `OUT_DIR` to change it) and the text card is printed.
  Older cards stay. If `latest` is missing, the script says so and fetches the newest dive.
  The pair arrives in one ssh call and is saved only when both files are whole. On a failed transfer it retries 5 times (`RETRIES`), then stops with an error. Set up the alias once:
  ```bash
  echo "alias get_card='/path/to/get_report_card.sh'" >> ~/.bashrc    # or ~/.zshrc
  ```
