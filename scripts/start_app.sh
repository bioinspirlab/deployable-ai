#!/usr/bin/env bash
#############################################################################
# Copyright (c) 2002-2021 MBARI
# Monterey Bay Aquarium Research Institute, all rights reserved.
#############################################################################
# start LRAUV backseat application in a screen session on BSC target

set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# $REPO -> `lrauv`/`mwt` symlinks; $REPO/lrauv (the helper root) -> helper's own
# top-level imports (LCM/supervisor/config). See README "lrauv bridge".
export PYTHONPATH="$REPO:$REPO/lrauv:${PYTHONPATH:-}"
CONFIG="$REPO/backseat_app/config/app_cfg.yaml"
export LCM_DEFAULT_URL="${LCM_DEFAULT_URL:-$(grep -E '^lcm_url:' "$CONFIG" | cut -d\' -f2)}"

echo "Configuring valid multicast route on mgbe1."
sudo /sbin/route add -net 224.0.0.0 netmask 240.0.0.0 dev "${LCM_IFACE:-mgbe1}" 2>/dev/null || true

echo "Starting adaptive backseat on $LCM_DEFAULT_URL"
# Unified repo venv (uv, py3.8) — see scripts/make_venv.sh.
VENV_PY="$REPO/.venv/bin/python"
# One new timestamped log per start (bs_logs/); $REPO/bs.log links to the newest.
# tee -i: a Ctrl-C in the screen session must not kill tee before the backseat logs its shutdown.
# The backseat must start even if log setup fails: fall back to appending to bs.log.
if BS_LOG="$("$REPO/scripts/new_bs_log.sh" "$REPO")" && [ -n "$BS_LOG" ]; then
  TEE_CMD="tee -i $BS_LOG"
else
  echo "new_bs_log.sh failed; appending to $REPO/bs.log" >&2
  TEE_CMD="tee -i -a $REPO/bs.log"
fi
exec /usr/bin/screen -Dm -S backseat-adaptive bash -c \
  "$VENV_PY $REPO/backseat_app/main.py -c $CONFIG 2>&1 | $TEE_CMD"
