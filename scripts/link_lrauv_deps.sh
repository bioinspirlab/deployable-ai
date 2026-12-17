#!/usr/bin/env bash
# Create the dependency-bridge symlinks this app needs at runtime:
#   $REPO/lrauv -> the lrauv-backseat-helper checkout  (provides lrauv.LCM/supervisor/config)
#   $REPO/mwt   -> lcm_types/mwt                        (provides the mwt LCM types)
# The run scripts put both $REPO and $REPO/lrauv on PYTHONPATH so that the triton
# code's `lrauv.*` imports AND the helper's own top-level (LCM/supervisor/config)
# imports both resolve. The symlinks are machine-specific and git-ignored.
#
# Override the helper location with: HELPER=/path/to/lrauv-backseat-helper ./scripts/link_lrauv_deps.sh
set -eu

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HELPER="${HELPER:-$HOME/software/lrauv-backseat-helper}"

if [ ! -d "$HELPER/LCM" ]; then
    echo "lrauv-backseat-helper not found at: $HELPER" >&2
    echo "Set HELPER=/path/to/lrauv-backseat-helper and re-run." >&2
    exit 1
fi

ln -sfn "$HELPER" "$REPO/lrauv"
ln -sfn lcm_types/mwt "$REPO/mwt"

echo "Linked:"
echo "  $REPO/lrauv -> $(readlink "$REPO/lrauv")"
echo "  $REPO/mwt   -> $(readlink "$REPO/mwt")"
