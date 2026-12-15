#!/usr/bin/env bash
# RES-007 live run. Usage: run.sh OUT_DIR    (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). collect.py deploys and observes,
# analyze.py judges (exit 1 when a required check fails).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res007} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
python3 "$HERE/collect.py" "$OUT" 2>&1 | tee "$OUT/collect.log"
echo "collect exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/analyze.log"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
