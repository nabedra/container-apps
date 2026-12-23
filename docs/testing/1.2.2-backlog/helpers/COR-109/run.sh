#!/usr/bin/env bash
# COR-109: one run on a live cluster, then the judgement. Usage: run.sh OUTDIR
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported and `live prepare && live enroll` done.
# Exit status is check.py's: 0 when every required check holds, 1 otherwise.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?output directory}")"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -d' ' -f1 >"$OUT/binary.sha256"
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] || { echo "run.py failed rc=$rc"; exit "$rc"; }
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
exit "${PIPESTATUS[0]}"
