#!/usr/bin/env bash
# Create a new timestamped backseat log and point <repo_dir>/bs.log at it.
# Usage: new_bs_log.sh <repo_dir>
# stdout: absolute path of the new log (nothing else). Messages go to stderr.
# Thin wrapper: the work is done by new_log.sh <repo_dir> bs (see that script).
set -eu

[ $# -eq 1 ] || { echo "usage: $0 <repo_dir>" >&2; exit 2; }
# readlink -f: find new_log.sh next to the real script, also when called through a symlink.
exec "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/new_log.sh" "$1" bs
