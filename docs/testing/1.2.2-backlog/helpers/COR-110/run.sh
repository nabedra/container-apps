#!/usr/bin/env bash
# COR-110: one run on a live cluster, then the judgement. Usage: run.sh OUTDIR [SEED ...]
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported and `live prepare && live enroll` done (NCA_BIN as for that cluster).
# Exit status is check.py's: 0 when every required check holds for every seed, 1 otherwise.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?output directory}")"
shift
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -d' ' -f1 >"$OUT/binary.sha256"
python3 "$HERE/run.py" "$OUT" "$@" 2>&1 | tee "$OUT/run.log"
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
exit "${PIPESTATUS[0]}"
