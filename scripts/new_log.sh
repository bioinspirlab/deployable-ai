#!/usr/bin/env bash
# Create a new timestamped log and point <repo_dir>/<name>.log at it.
# Usage: new_log.sh <repo_dir> <name>      (<name>: lowercase letters only, e.g. cam)
# Creates <repo_dir>/<name>_logs/<name>_<UTC %Y%m%dT%H%M%SZ>.log and a relative
# link <repo_dir>/<name>.log -> <name>_logs/<file>.
# stdout: absolute path of the new log (nothing else). Messages go to stderr.
# A legacy regular <name>.log is moved into <name>_logs/, never deleted or overwritten.
set -eu

usage() { echo "usage: $0 <repo_dir> <name>   (name: [a-z]+)" >&2; exit 2; }
[ $# -eq 2 ] || usage
NAME="$2"
# Explicit list, not [a-z]: a range can match non-ASCII letters in UTF-8 locales.
case "$NAME" in ""|*[!abcdefghijklmnopqrstuvwxyz]*) usage ;; esac

REPO="$(cd "$1" && pwd)"
DIR="$REPO/${NAME}_logs"
LINK="$REPO/${NAME}.log"
mkdir -p "$DIR"

# Print a path that does not exist yet: $1 + optional _N suffix + $2.
unique_path() {
  local base="$1" ext="$2" n=0 p
  p="$base$ext"
  while [ -e "$p" ] || [ -L "$p" ]; do
    n=$((n + 1))
    p="${base}_${n}${ext}"
  done
  printf '%s' "$p"
}

if [ -f "$LINK" ] && [ ! -L "$LINK" ]; then
  stamp="$(date -u -r "$LINK" +%Y%m%dT%H%M%SZ)"
  dest="$(unique_path "$DIR/${NAME}_${stamp}_legacy" .log)"
  mv -n "$LINK" "$dest"
  # mv -n can return 0 without moving (destination appeared, older coreutils).
  # Then ln below would replace the only copy, so stop and let the caller append.
  if [ -f "$LINK" ] && [ ! -L "$LINK" ]; then
    echo "new_log: legacy ${NAME}.log not moved; leaving it in place" >&2
    exit 1
  fi
  echo "new_log: moved legacy ${NAME}.log to $dest" >&2
fi

now="$(date -u +%Y%m%dT%H%M%SZ)"
n=0
new="$DIR/${NAME}_${now}.log"
# noclobber: creation fails if the file exists, so an existing log is never truncated.
while ! ( set -o noclobber; : > "$new" ) 2>/dev/null; do
  n=$((n + 1))
  [ "$n" -lt 1000 ] || { echo "new_log: cannot create log in $DIR" >&2; exit 1; }
  new="$DIR/${NAME}_${now}_${n}.log"
done

# -T: fail (instead of linking inside it) if <name>.log is a directory.
ln -sfnT "${NAME}_logs/$(basename "$new")" "$LINK"
printf '%s\n' "$new"
