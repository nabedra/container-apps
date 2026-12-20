#!/usr/bin/env bash
# COR-205 live run. Usage: run.sh OUT_DIR [SEED]   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor205} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
export COR205_SEED=${2:-${COR205_SEED:-}}
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
