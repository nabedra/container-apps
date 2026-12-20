#!/usr/bin/env bash
# COR-013 live run. Usage: run.sh OUT_DIR
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; FLEET_SIZE=3 bash helpers/shared/fleet.sh up LOG; bash enroll.sh
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src PYTHONDONTWRITEBYTECODE=1
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
python3 "$HERE/check.py" "$OUT" >"$OUT/check.log" 2>&1
echo "check exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
tail -n 25 "$OUT/check.log" | cut -c1-300
