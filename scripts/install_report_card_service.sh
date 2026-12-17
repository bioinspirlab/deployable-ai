#!/usr/bin/env bash
# Install and start the mission report card service (scripts/report_card.service).
# Run on the vehicle Jetson from the repo: ./scripts/install_report_card_service.sh
# It does not change backseat_app.service.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT="$REPO/scripts/report_card.service"

if [ ! -x "$REPO/.venv/bin/python" ]; then
  echo "error: $REPO/.venv/bin/python not found (see scripts/make_venv.sh)" >&2
  exit 1
fi
if [ "$REPO" != "/home/dsbi/software/triton-deployable-ai" ]; then
  echo "warning: the unit file uses /home/dsbi/software/triton-deployable-ai, not $REPO" >&2
fi

sudo cp "$UNIT" /etc/systemd/system/report_card.service
sudo systemctl daemon-reload
sudo systemctl enable --now report_card.service
systemctl --no-pager status report_card.service || true
echo "Logs: journalctl -u report_card -f"
echo "Cards: $REPO/report_card/latest.png and latest.txt"
