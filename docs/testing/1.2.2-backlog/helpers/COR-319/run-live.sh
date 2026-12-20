#!/usr/bin/env bash
# COR-319, live half. Usage: run-live.sh OUT_DIR [--control]
# Needs live-up.sh done (cluster up with a slow registry). COR319_SETTLE_MS (default 5000) is the scaled usage_settle.
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor319} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
export PYTHONPATH=$ROOT/sdk/python/src
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
cd "$ROOT" || exit 1
uptime >"$OUT/uptime-start.txt"
git rev-parse HEAD >"$OUT/commit.txt"
python3 "$HERE/live_collect.py" "$OUT" >"$OUT/collect.log" 2>&1
echo "collect exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
tail -5 "$OUT/collect.log"
python3 "$HERE/analyze.py" "$OUT" ${2:+"$2"} >"$OUT/analyze.log" 2>&1
echo "analyze exit $?" >>"$OUT/exit.txt"
cut -c1-700 "$OUT/analyze.log"
cat "$OUT/uptime-start.txt" "$OUT/uptime-end.txt"
