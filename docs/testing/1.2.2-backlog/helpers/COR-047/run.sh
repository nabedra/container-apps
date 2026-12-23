#!/usr/bin/env bash
# COR-047 live run. Usage: run.sh OUT_DIR   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE; NCA_BIN names the binary of the cluster (recorded only).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor047} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
python3 "$HERE/images.py" "$OUT/images.json" 2>&1 | tee "$OUT/images.log"
[ "${PIPESTATUS[0]}" = 0 ] || exit 2
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/check.py" "$OUT" "$OUT/images.json" 2>&1 | tee "$OUT/check.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
