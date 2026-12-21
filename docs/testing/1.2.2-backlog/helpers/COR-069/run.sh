#!/usr/bin/env bash
# COR-069 live run. Usage: run.sh [product|mutant]
#   mutant: ~/nca123/rel/mut-COR-069 is the daemon (built from adopt-by-pod-and-generation.patch with ~/nca123/bin/mutant); case a only.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor069} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:-product}
export OUT=$HERE/out-$MODE COR069_MODE=$MODE
rm -rf "$OUT"; mkdir -p "$OUT"
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-COR-069 COR069_CASES=a; fi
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
cut -c1-700 "$OUT/run.log" | tail -60
