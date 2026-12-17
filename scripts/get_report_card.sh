#!/bin/bash
# get_report_card.sh - copy a Triton mission report card (PNG + text) from the backseat to THIS computer.
# Run it on your own Linux or macOS computer, not on the vehicle. It needs only ssh and tar, and a host
# alias in your ~/.ssh/config (triton-bs = via the frontseat, triton-cell-bs = via cell).
#
#   get_report_card.sh [host] [card]
#     host  ssh host alias (default triton-bs)
#     card  latest (default) | a dive name like dive_20261125T231936Z | list
#
#   get_report_card.sh                                  # latest card, via the MBARI network
#   get_report_card.sh triton-cell-bs list              # list the cards on the vehicle
#   get_report_card.sh triton-cell-bs dive_20261125T231936Z
#
# Files go to ${OUT_DIR:-$HOME/report_cards/<host>} as <dive>.png and <dive>.txt (older cards are kept).
# The pair is streamed in one ssh call and only moved into place when both files arrived whole.
# If latest.* is missing or incomplete on the vehicle, the newest complete dive is used (and it says so).
# Optional: REMOTE_DIR (card folder on the backseat, default software/triton-deployable-ai/report_card
# under its home), RETRIES (default 5), RETRY_PAUSE (seconds, default 5).
# Exit codes: 1 usage, 2 cannot reach the backseat, 3 card or card folder not found,
#             4 transfer failed after RETRIES tries.
# Alias for your ~/.bashrc or ~/.zshrc:  alias get_card='/path/to/get_report_card.sh'
set -u
HOST=${1:-triton-bs}
CARD=${2:-latest}
RD=${REMOTE_DIR:-software/triton-deployable-ai/report_card}
OUT=${OUT_DIR:-$HOME/report_cards/$HOST}
RETRIES=${RETRIES:-5}
PAUSE=${RETRY_PAUSE:-5}
SSH_OPTS="-o ConnectTimeout=20 -o ServerAliveInterval=10 -o ServerAliveCountMax=3"

die() { echo "get_report_card: $2" >&2; exit "$1"; }
case $CARD in
  *[!A-Za-z0-9_]*) die 1 "bad card name '$CARD' (use latest, list, or a name like dive_20261125T231936Z)" ;;
esac

# Remote scripts. Exit 10 = card folder missing, 11 = card (or any card) missing.
LIST='cd "$D" 2>/dev/null || exit 10
out=$(stat -c "%n  %s bytes  %y" dive_*.png dive_*.txt latest.png latest.txt 2>/dev/null | sort -r)
[ -n "$out" ] || exit 11
echo "$out"'
FETCH='cd "$D" 2>/dev/null || exit 10
note() { echo "get_report_card: $*" >&2; }
S=$C
if [ "$C" = latest ]; then
  S=
  [ -f latest.txt ] && S=$(sed -n "s/^Log file: \(dive_[0-9TZ]*\)\.csv.*/\1/p" latest.txt | head -n 1)
  if [ -z "$S" ] || [ ! -f "$S.png" ] || [ ! -f "$S.txt" ]; then
    if [ -f latest.txt ]; then note "latest.txt does not name a complete dive; using the newest complete dive"
    else note "latest.txt is missing (no dive deeper than 10 m yet); using the newest complete dive"; fi
    S=
    for f in $(ls dive_*.png 2>/dev/null | sort -r); do
      if [ -f "${f%.png}.txt" ]; then S=${f%.png}; break; fi
    done
  fi
fi
[ -n "$S" ] && [ -f "$S.png" ] && [ -f "$S.txt" ] || exit 11
note "sending $S"
tar cf - "$S.png" "$S.txt"'
# values go in shell-quoted (printf %q), so spaces and ; in REMOTE_DIR are harmless
remote_cmd() { echo "D=$(printf %q "$RD"); C=$(printf %q "$CARD"); $1"; }

# shellcheck disable=SC2086
if [ "$CARD" = list ]; then
  res=$(ssh $SSH_OPTS "$HOST" "$(remote_cmd "$LIST")"); rc=$?
  case $rc in
    0) echo "$res"; exit 0 ;;
    255) die 2 "cannot reach $HOST" ;;
    10) die 3 "card folder $RD not found on $HOST" ;;
    11) die 3 "no report cards on $HOST ($RD)" ;;
    *) die 4 "listing failed on $HOST (exit $rc)" ;;
  esac
fi

mkdir -p "$OUT" || die 1 "cannot create $OUT"
T=
trap '[ -n "$T" ] && rm -rf "$T"' EXIT
n=1; kind=4
while :; do
  T=$(mktemp -d "$OUT/.tmp.XXXXXX") || die 1 "cannot make a temp folder in $OUT"
  # shellcheck disable=SC2086
  ssh $SSH_OPTS "$HOST" "$(remote_cmd "$FETCH")" | tar xf - -C "$T" 2>/dev/null
  ps=("${PIPESTATUS[@]}"); rc=${ps[0]}; trc=${ps[1]}
  case $rc in
    10) die 3 "card folder $RD not found on $HOST" ;;
    11) die 3 "card $CARD not found on $HOST ($RD); try: $0 $HOST list" ;;
  esac
  if [ "$rc" -eq 0 ] && [ "$trc" -eq 0 ]; then
    set -- "$T"/*.png; P=$1
    NAME=$(basename "$P" .png)
    if [ -s "$T/$NAME.png" ] && [ -s "$T/$NAME.txt" ] && [ "$(ls -A "$T" | wc -l)" -eq 2 ]; then break; fi
    kind=4
  elif [ "$rc" -eq 255 ]; then kind=2; else kind=4; fi
  rm -rf "$T"; T=
  [ "$n" -lt "$RETRIES" ] || die "$kind" "$([ "$kind" -eq 2 ] && echo "cannot reach $HOST" || echo "transfer failed") after $RETRIES tries (link down? try again)"
  echo "attempt $n of $RETRIES failed, retrying in ${PAUSE}s..." >&2
  n=$((n + 1)); sleep "$PAUSE"
done
# Two renames on one file system. If the second fails, remove the first: no half pair.
mv "$T/$NAME.png" "$OUT/" || die 4 "cannot move files into $OUT"
mv "$T/$NAME.txt" "$OUT/" || { rm -f "$OUT/$NAME.png"; die 4 "cannot move files into $OUT"; }
echo "Saved: $OUT/$NAME.png"
echo "Saved: $OUT/$NAME.txt"
echo
cat "$OUT/$NAME.txt"
