#!/usr/bin/env bash
# LCM Logger for TritonCam
# Logs all LCM channels EXCEPT those matching EXCLUDE (default: MANTA_.*).
#
# Uses lcm-logger's native --split-mb (size) and SIGHUP (time) for in-process
# rotation, so a new file is opened without restarting the logger. The same
# lcm-logger keeps its LCM subscription across splits, so no events are
# dropped at rotation boundaries (the older kill-and-restart approach was
# measured to drop ~5.7 sec of frames per rotation while the old logger
# flushed and the new one bound to the bus).
#
# Rotation fires whichever comes first:
#   - file size exceeds MAX_SIZE_GB
#   - SPLIT_MIN minutes have elapsed since the last rotation (if --split-min > 0)
#
# One invocation of this script = one dive. Each fresh start gets its own
# strftime'd base filename; lcm-logger appends a numeric suffix per split:
#   Triton57_lcm_20260616T200713Z.lcmlog       (first chunk, no suffix or .0)
#   Triton57_lcm_20260616T200713Z.lcmlog.1     (after first split)
#   Triton57_lcm_20260616T200713Z.lcmlog.2
#   ...
# A new dive (system reboot, mission restart) produces a new base timestamp.
#
# Usage:
#   ./lcm_logger.sh [--config <path>] [--max-size-gb <N>] [--split-min <M>] [--exclude <regex>]

set -u

# =============================================================================
# Configurable constants
# =============================================================================
LCM_URL="udpm://239.255.76.67:7667?ttl=0&recv_buf_size=268435456"
CONFIG_FILE="$(dirname "$(realpath "$0")")/camera_config.yaml"
LOG_SUBDIR="lcm_logs"
MAX_SIZE_GB=20
SPLIT_MIN=0                 # 0 = disabled (size-only via --split-mb)
EXCLUDE_CHANNEL="MANTA_.*"

# =============================================================================
# Parse CLI overrides
# =============================================================================
while [[ $# -gt 0 ]]; do
    case "$1" in
        --config)      CONFIG_FILE="$2";     shift 2 ;;
        --max-size-gb) MAX_SIZE_GB="$2";     shift 2 ;;
        --split-min)   SPLIT_MIN="$2";       shift 2 ;;
        --exclude)     EXCLUDE_CHANNEL="$2"; shift 2 ;;
        *) echo "Unknown argument: $1"; exit 1 ;;
    esac
done

# =============================================================================
# Read deployment config (prefix + base_path) from camera_config.yaml
# =============================================================================
DEFAULT_PREFIX="Triton53"
DEFAULT_BASE_PATH="/mnt/nvmeData/TritonCam"

read_config() {
    python3 - "$CONFIG_FILE" <<'PYEOF'
import sys, yaml
try:
    with open(sys.argv[1]) as f:
        cfg = yaml.safe_load(f)
    dep = cfg.get('deployment', {})
    print(dep.get('prefix', ''))
    print(dep.get('base_path', ''))
except Exception:
    print('')
    print('')
PYEOF
}

if command -v python3 &>/dev/null && [[ -f "$CONFIG_FILE" ]]; then
    mapfile -t _cfg < <(read_config)
    PREFIX="${_cfg[0]:-$DEFAULT_PREFIX}"
    BASE_PATH="${_cfg[1]:-$DEFAULT_BASE_PATH}"
else
    echo "Warning: cannot read config, using defaults"
    PREFIX="$DEFAULT_PREFIX"
    BASE_PATH="$DEFAULT_BASE_PATH"
fi

LOG_DIR="${BASE_PATH}/${PREFIX}_${LOG_SUBDIR}"
SPLIT_MB=$(( MAX_SIZE_GB * 1024 ))
SPLIT_HUP_SEC=$(( SPLIT_MIN * 60 ))   # 0 if --split-min not set

# =============================================================================
# State
# =============================================================================
LOGGER_PID=""
SIGHUP_PID=""
STOP=0

# =============================================================================
# Helpers
# =============================================================================
timestamp() {
    date -u +"%Y%m%dT%H%M%SZ"
}

kill_sighup_sidecar() {
    if [[ -n "$SIGHUP_PID" ]]; then
        kill "$SIGHUP_PID" 2>/dev/null || true
        wait "$SIGHUP_PID" 2>/dev/null || true
        SIGHUP_PID=""
    fi
}

cleanup() {
    STOP=1
    echo ""
    echo "[$(timestamp)] Shutting down LCM logger..."
    kill_sighup_sidecar
    if [[ -n "$LOGGER_PID" ]]; then
        kill "$LOGGER_PID" 2>/dev/null || true
        wait "$LOGGER_PID" 2>/dev/null || true
        LOGGER_PID=""
    fi
    echo "[$(timestamp)] Done."
    exit 0
}

trap cleanup SIGINT SIGTERM

# =============================================================================
# Main loop
# =============================================================================
mkdir -p "$LOG_DIR"

echo "[$(timestamp)] LCM Logger starting"
echo "  URL:       $LCM_URL"
echo "  Log dir:   $LOG_DIR"
echo "  Split at:  ${MAX_SIZE_GB} GB (lcm-logger native --split-mb=${SPLIT_MB})"
if [[ $SPLIT_HUP_SEC -gt 0 ]]; then
    echo "  Also at:   ${SPLIT_MIN} min (periodic SIGHUP)"
else
    echo "  Time split: disabled (size-only)"
fi
echo "  Exclude:   $EXCLUDE_CHANNEL"
echo "  Config:    $CONFIG_FILE"
echo ""

while [[ $STOP -eq 0 ]]; do
    BASE="${LOG_DIR}/${PREFIX}_lcm_$(timestamp).lcmlog"
    echo "[$(timestamp)] Starting logger → ${BASE}.*"

    # -v: invert channel filter (log everything EXCLUDE doesn't match)
    # -i: required by --split-mb; appends a numeric suffix per split so files don't clobber each other
    # --split-mb: rotate when current split exceeds this many MB
    # Same process across splits → no LCM rebind, no rotation gap.
    lcm-logger -l "$LCM_URL" -c "$EXCLUDE_CHANNEL" -v \
               --split-mb "$SPLIT_MB" -i \
               "$BASE" &
    LOGGER_PID=$!

    # Time-based rotation sidecar: every SPLIT_HUP_SEC seconds, send SIGHUP
    # to the running lcm-logger so it rotates internally. Exits when the
    # logger dies (kill -0 fails) or we get shut down (STOP=1).
    if [[ $SPLIT_HUP_SEC -gt 0 ]]; then
        (
            while kill -0 "$LOGGER_PID" 2>/dev/null; do
                sleep "$SPLIT_HUP_SEC"
                kill -SIGHUP "$LOGGER_PID" 2>/dev/null || break
            done
        ) &
        SIGHUP_PID=$!
    fi

    wait "$LOGGER_PID" 2>/dev/null
    EXIT_CODE=$?
    LOGGER_PID=""
    kill_sighup_sidecar

    if [[ $STOP -eq 1 ]]; then
        break
    fi

    # 0 = clean exit; 130 = SIGINT; 143 = SIGTERM. Anything else is unexpected.
    if [[ $EXIT_CODE -ne 0 && $EXIT_CODE -ne 130 && $EXIT_CODE -ne 143 ]]; then
        echo "[$(timestamp)] Logger exited unexpectedly (code $EXIT_CODE), restarting in 5s..."
        sleep 5
    fi
done
