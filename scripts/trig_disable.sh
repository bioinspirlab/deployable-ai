#!/usr/bin/env bash
# =============================================================================
# Stop the Triton camera strobes/trigger.
#
# The backseat enables boost+trigger on startup (camera_serial_control: true).
# On a CLEAN backseat shutdown it sends trigdisable+boostdisable, but a hard
# reboot/kill skips that — so the controller keeps strobing (latched on) even
# after the camera process dies. This frees /dev/ttyTHS0 and sends the same
# trigdisable + boostdisable the frontseat would (via TritonControl), with no
# picocom or frontseat needed.
#
#   ./scripts/trig_disable.sh                 # stop backseat + disable strobes
#   TRITON_SERIAL_PORT=/dev/ttyXXX ./scripts/trig_disable.sh
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${TRITON_SERIAL_PORT:-/dev/ttyTHS0}"
PY="$REPO/.venv/bin/python"

echo "[trig_disable] stopping the backseat so $PORT is free..."
sudo systemctl stop backseat_app.service 2>/dev/null || true
pkill -f 'backseat_app/main.py' 2>/dev/null || true
sleep 1

echo "[trig_disable] sending trigdisable + boostdisable on $PORT ..."
PYTHONPATH="$REPO" "$PY" - "$PORT" <<'PY'
import sys, time
from backseat_app.platform.triton_control import TritonControl
tc = TritonControl(serial_port=sys.argv[1], set_clock=False)
if not tc.serial_port_open:
    print(f"ERROR: could not open {sys.argv[1]} — is the backseat still holding it?"); sys.exit(1)
tc.trig_disable(); time.sleep(0.2)
tc.boost_disable(); time.sleep(0.3)
print("OK: trigdisable + boostdisable sent — strobes should be off.")
PY
