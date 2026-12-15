#!/usr/bin/env bash
# REC-025: one run on a live cluster, then the judgement. Usage: run.sh OUTDIR     (REPS=1,2,3,4,5 by default)
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported and `live prepare && live enroll` done.
# Exit status is check.py's: 0 when every required check holds in every repetition, 1 otherwise.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:?output directory}"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
echo "uptime at start: $(uptime)" | tee "$OUT/uptime.txt"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -d' ' -f1 >"$OUT/binary.sha256"
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
status=${PIPESTATUS[0]}
echo "uptime at end: $(uptime)" | tee -a "$OUT/uptime.txt"
exit "$status"
