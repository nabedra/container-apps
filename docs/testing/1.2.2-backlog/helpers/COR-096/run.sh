#!/usr/bin/env bash
# COR-096 live run. Usage: run.sh OUT_DIR      (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# For the control: live clean, then the same with NCA_BIN=~/nca123/rel/mut-COR-096 (see the evidence note).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor096} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" >>"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log" | cut -c1-1200
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
