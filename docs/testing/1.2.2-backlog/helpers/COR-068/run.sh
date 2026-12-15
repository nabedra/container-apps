#!/usr/bin/env bash
# COR-068 live run. Usage: run.sh [product|mutant]
#   mutant: ~/nca123/rel/mut-COR-068 is the daemon (built from never-restart-exited.patch with ~/nca123/bin/mutant).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor068} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:-product}
export OUT=$HERE/out-$MODE COR068_MODE=$MODE
rm -rf "$OUT"; mkdir -p "$OUT"
[ "$MODE" = mutant ] && export NCA_BIN=$HOME/nca123/rel/mut-COR-068
export NCA_BIN_USED=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
LIVE=$HOME/nca123/bin/live
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" clean >"$OUT/clean.log" 2>&1
  "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
fi
sha256sum "$NCA_BIN_USED" >"$OUT/binary.sha256"
uptime >"$OUT/uptime.txt"
python3 "$HERE/check.py" >"$OUT/run.log" 2>&1
echo "exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
cut -c1-900 "$OUT/run.log" | grep -v "^[0-9:]* ACTION" | tail -60
