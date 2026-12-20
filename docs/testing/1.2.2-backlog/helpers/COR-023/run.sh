#!/usr/bin/env bash
# COR-023 run. Usage: run.sh OUT_DIR [SEEDS]   (cluster up: up.sh [NCA_BIN]; same LIVE_PREFIX and LIVE_SUBNET_PREFIX)
# SEEDS defaults to 1,2,3,4,5,6,7,8,9,10. check.py exits 1 when a check fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor023} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
SEEDS=${2:-1,2,3,4,5,6,7,8,9,10}
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src PYTHONDONTWRITEBYTECODE=1
uptime >"$OUT/uptime.txt"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" >"$OUT/binary.sha256"
git -C "$HERE" rev-parse HEAD >"$OUT/commit.txt"
python3 "$HERE/check.py" "$OUT" --seeds "$SEEDS" >"$OUT/stdout.log" 2>&1
echo "check exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
tail -n 60 "$OUT/run.log"
