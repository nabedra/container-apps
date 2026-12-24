#!/usr/bin/env bash
# IDM-011 run. Usage: run.sh OUT_DIR   (the cluster is up: up.sh, init.sh, retune.sh; one cluster per run, product or control)
#   product:  NCA_BIN=$HOME/nca123/rel/nca-acee3f27, control: NCA_BIN=$HOME/nca123/rel/mut-IDM-011 (only to name the binary in the record)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm011} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.244} LIVE_CLONE=${LIVE_CLONE:-t13}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX} PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
git -C "$HERE" rev-parse HEAD >"$OUT/commit.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
nice -n 5 python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log" | cut -c1-400
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
