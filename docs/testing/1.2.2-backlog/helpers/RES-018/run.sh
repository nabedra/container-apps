#!/usr/bin/env bash
# RES-018 live run. Usage: run.sh OUT_DIR   (cluster up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN as for `live`; RES018_LABEL names the build (product or mutant).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res018} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t10}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
