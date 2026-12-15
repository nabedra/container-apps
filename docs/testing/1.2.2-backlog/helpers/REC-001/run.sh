#!/usr/bin/env bash
# REC-001 live run. Usage: run.sh [product|mutant]
#   mutant: ~/nca123/rel/mut-REC-001 (built with ~/nca123/bin/mutant from recreate-at-start.patch) is the daemon.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster.
# REC001_SEED fixes the seed, REC001_KILLS the kills per machine (the record: 10).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:-product}
export OUT=$HERE/out-$MODE
mkdir -p "$OUT"
[ "$MODE" = mutant ] && export NCA_BIN=$HOME/nca123/rel/mut-REC-001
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
echo "check exit $?" >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" >"$OUT/analysis.log" 2>&1
echo "analyze exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
tail -30 "$OUT/run.log" | cut -c1-600
cut -c1-1500 "$OUT/analysis.log"
