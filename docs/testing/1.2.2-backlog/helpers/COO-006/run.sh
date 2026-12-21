#!/usr/bin/env bash
# COO-006: runs check.py on the cluster of cluster8.sh. Usage: run.sh OUT_DIR [check.py options]
# Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX (as the cluster was made).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-coo006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.245}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
{ echo "start $(date -u +%FT%TZ)"; uptime; } >"$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT" "$@" 2>&1 | tee "$OUT/run.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
{ echo "end $(date -u +%FT%TZ)"; uptime; } >>"$OUT/uptime.txt"
