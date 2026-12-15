#!/usr/bin/env bash
# EDGE-019 live run. Usage: run.sh OUT_DIR   (cluster up: bash up.sh LOG_FILE)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE; NCA_BIN names the binary of the cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge019} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
