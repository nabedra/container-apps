#!/usr/bin/env bash
# COR-111: one run on a live cluster, then the judgement. Usage: run.sh OUTDIR
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported and `live prepare && live enroll` done.
# Exit status is check.py's: 0 when every required check holds, 1 otherwise.
# The record judges gaps in time (1.0 to 1.25 times the nominal retry delay), so this run is made on the laptop,
# behind the load gate of run.py (1-minute load below 8, checked every 30 s for up to 30 minutes).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?output directory}")"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -d' ' -f1 >"$OUT/binary.sha256"
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
[ "${PIPESTATUS[0]}" = 0 ] || { echo "run.py failed"; exit 2; }
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
judged=${PIPESTATUS[0]}
python3 "$HERE/stamps.py" "$OUT" "$LIVE_SUBNET_PREFIX.30" >"$OUT/stamps.log" 2>&1
python3 "$HERE/outside.py" "$OUT" >"$OUT/outside.log" 2>&1
exit "$judged"
