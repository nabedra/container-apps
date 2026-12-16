#!/usr/bin/env bash
# COR-125 live half. Usage: run-live.sh OUT_DIR   (NCA_BIN names the binary; default rel/CURRENT)
# Builds a five-machine cluster, enrols it one step at a time while check.py observes, leaves the cluster up.
# Remove it with: LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_CLONE=... live5.sh clean
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor125} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
sha256sum "$NCA_BIN" | cut -c1-16 >"$OUT/binary-sha256-prefix.txt"
uptime >"$OUT/uptime.txt"
bash "$HERE/live5.sh" prepare >"$OUT/prepare.log" 2>&1 || { echo "prepare failed"; tail -5 "$OUT/prepare.log"; exit 1; }
bash "$HERE/live5.sh" install >"$OUT/install.log" 2>&1 || { echo "install failed"; tail -5 "$OUT/install.log"; exit 1; }
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
