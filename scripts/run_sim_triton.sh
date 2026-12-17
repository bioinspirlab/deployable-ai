#!/usr/bin/env bash

# =============================================================================
# Triton LRAUV Backseat Simulation Launcher
# =============================================================================

# Configuration
CONTAINER_NAME="sandbox"
MBARI_WS="/home/developer/mbari_ws"
WORLD="portuguese_ledge"
RTF="5.0"   # cap sim real-time-factor 

VEHICLE="${2:-tethys}"

# Per-vehicle LCM multicast group
case "$VEHICLE" in
  brizo)  LCM_URL="udpm://239.255.76.61:7667?ttl=1" ;;
  daphne) LCM_URL="udpm://239.255.76.62:7667?ttl=1" ;;
  galene) LCM_URL="udpm://239.255.76.63:7667?ttl=1" ;;
  makai)  LCM_URL="udpm://239.255.76.64:7667?ttl=1" ;;
  pontus) LCM_URL="udpm://239.255.76.65:7667?ttl=1" ;;
  triton) LCM_URL="udpm://239.255.76.66:7667?ttl=1" ;;
  tethys) LCM_URL="udpm://239.255.76.67:7667?ttl=1" ;;
  *) echo "unknown vehicle: $VEHICLE"; exit 1 ;;
esac

CONFIG="./backseat_app/config/app_cfg_${VEHICLE}.yml"
[ -f "$CONFIG" ] || CONFIG="./backseat_app/config/app_cfg_sim.yaml"
[ -f "$CONFIG" ] || CONFIG="./backseat_app/config/app_cfg.yaml"

# Mission selection: first argument or default
MISSION="${1:-adaptive_yoyo}"
MISSION_FILE="Engineering/${MISSION}.tl"

echo "============================================="
echo "  LRAUV Launch — Vehicle: ${VEHICLE}  Mission: ${MISSION}"
echo "============================================="

# --- 1. CLEANUP ---
echo "[1/5] Killing existing sim tmux sessions..."
for s in $(tmux ls -F '#S' 2>/dev/null | grep -E '^(gazebo-sim|vehicle-|backseat-|sensor-)'); do
    tmux kill-session -t "$s" 2>/dev/null || true
done
sleep 2

# --- 2. LAUNCH GAZEBO (THE OCEAN) ---
echo "[2/5] Starting Gazebo Simulation..."
tmux new -d -s gazebo-sim

if docker ps -q -f "name=^${CONTAINER_NAME}$" | grep -q .; then
        tmux send-keys -t gazebo-sim.0 "cd ../../lrauv-application/" ENTER
        tmux send-keys -t gazebo-sim.0 "./reenter" ENTER
else
        tmux send-keys -t gazebo-sim.0 "cd ../../lrauv-application/" ENTER
        tmux send-keys -t gazebo-sim.0 "./enter" ENTER
fi
tmux send-keys -t gazebo-sim.0 "pkill -f gz" ENTER
if [ -n "$HEADLESS" ] || [ -z "$DISPLAY$WAYLAND_DISPLAY" ]; then
    echo "       No display (or HEADLESS=1): running gz sim server-only (-s)."
    GZ_FLAGS="-r -s"
else
    GZ_FLAGS="-r"
fi
tmux send-keys -t gazebo-sim.0 "gz sim $GZ_FLAGS ~/mbari_ws/Tools/gz/worlds/portuguese_ledge.sdf" ENTER

# portuguese_ledge.sdf loads bathymetry + ocean physics 
echo "       Waiting 45 seconds for Gazebo to initialize..."
sleep 45

# Cap real-time-factor at runtime
echo "       Capping RTF to ${RTF}x..."
docker exec $CONTAINER_NAME /entrypoint.sh bash -c "gz service -s /world/${WORLD}/set_physics --reqtype gz.msgs.Physics --reptype gz.msgs.Boolean --timeout 5000 --req 'max_step_size: 0.02, real_time_factor: ${RTF}'" >/dev/null 2>&1 || true

# --- 3. LAUNCH TRITON (THE FRONTSEAT) ---
echo "[3/5] Starting ${VEHICLE} Frontseat..."
tmux new -d -s vehicle-$VEHICLE

tmux send-keys -t vehicle-$VEHICLE.0 "cd ../../lrauv-application/" ENTER
tmux send-keys -t vehicle-$VEHICLE.0 "./reenter" ENTER

tmux send-keys -t vehicle-$VEHICLE.0 "cd $MBARI_WS/vehicles" ENTER
tmux send-keys -t vehicle-$VEHICLE.0 "export LCM_DEFAULT_URL='$LCM_URL'" ENTER
tmux send-keys -t vehicle-$VEHICLE.0 "./run_lrauv $VEHICLE" ENTER

# Give run_lrauv time to spawn the vehicle model in Gazebo
sleep 20
echo "       Loading Mission: ${MISSION_FILE}..."
tmux send-keys -t vehicle-$VEHICLE.0 "load ${MISSION_FILE}" ENTER
sleep 5
tmux send-keys -t vehicle-$VEHICLE.0 "set ${MISSION}.MaxSafeDepth 220 meter" ENTER
sleep 1
tmux send-keys -t vehicle-$VEHICLE.0 "set ${MISSION}.Repeat 500 count" ENTER
sleep 1
tmux send-keys -t vehicle-$VEHICLE.0 "run" ENTER

# --- 4. LAUNCH BACKSEAT (PYTHON) ---
# Use python3.8 directly (has lcm + lrauv packages); backseat_app entry point
# is only available after building the wheel, which isn't required for dev use.
echo "[4/5] Starting Backseat Python Node..."
tmux new -d -s backseat-$VEHICLE
tmux send-keys -t backseat-$VEHICLE.0 "export LCM_DEFAULT_URL='$LCM_URL'" ENTER
tmux send-keys -t backseat-$VEHICLE.0 "cd $(pwd)" ENTER
# Run backseat_app in a restart loop 
tmux send-keys -t backseat-$VEHICLE.0 "bash -c 'while true; do PYTHONPATH=$(pwd):$(pwd)/lrauv python3.8 ./backseat_app/main.py -c $CONFIG -s $MISSION; echo \"[restart] backseat_app exited — restarting in 3s (mirrors systemd Restart=on-failure)\"; sleep 3; done'" ENTER

# --- 5. LAUNCH DETECTION PRODUCER ---
# 'virtual' = simulated sensor (Gazebo, no camera); 'triton' = YOLO on the real camera
DETECTION_SOURCE=$(grep -E '^detection_source:' "$CONFIG" | sed -E "s/.*:[[:space:]]*'?([a-zA-Z_]+)'?.*/\1/")
if [ "$DETECTION_SOURCE" = "virtual" ]; then
    echo "[5/5] detection_source='virtual' — backseat runs the virtual sensor in-process."
    SENSOR_CMD=""
elif [ "$DETECTION_SOURCE" = "triton" ]; then
    echo "[5/5] Starting Detection Sensor (YOLO)..."
    SENSOR_CMD="./backseat_app/detection/detection_node.py"
else
    echo "[5/5] detection_source='$DETECTION_SOURCE' unknown — no producer started."
    SENSOR_CMD=""
fi
if [ -n "$SENSOR_CMD" ]; then
    tmux new -d -s sensor-$VEHICLE
    tmux send-keys -t sensor-$VEHICLE.0 "export LCM_DEFAULT_URL='$LCM_URL'" ENTER
    tmux send-keys -t sensor-$VEHICLE.0 "cd $(pwd)" ENTER
    tmux send-keys -t sensor-$VEHICLE.0 "PYTHONPATH=$(pwd):$(pwd)/lrauv python3.8 $SENSOR_CMD -c $CONFIG" ENTER
fi

echo "==================================================="
echo "  Vehicle: $VEHICLE   Bus: $LCM_URL   RTF: ${RTF}x"
echo "USEFUL COMMANDS:"
echo "  View Gazebo:       tmux attach -t gazebo-sim"
echo "  View Frontseat:    tmux attach -t vehicle-$VEHICLE"
echo "  View Backseat:     tmux attach -t backseat-$VEHICLE"
echo "  View Sensor:       tmux attach -t sensor-$VEHICLE"
echo "  Watch flow:        LCM_DEFAULT_URL='$LCM_URL' PYTHONPATH=\$(pwd) python3.8 scripts/lcm_monitor.py"
echo "  Kill everything:   tmux kill-server"
echo "==================================================="