#!/usr/bin/env bash
# FT-001 live run. Usage: run.sh [all|setup|product|control|collect|analyze]
#   all (default): fresh cluster (live clean, prepare, enroll), setup, product, control (a round with the container engine
#   restarted inside the window), collect, analyze the product rounds, analyze the control (its check must fail).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster.
# The record's 120 s hold is built in; FT001_HOLD (seconds) shortens it for trials only and must not be set for a run.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export OUT=${OUT:-$HERE/out}
export NCA_BIN=${NCA_BIN:-/home/dev/nca123/rel/nca-4d75c7d5}
export NCA_BIN_USED=$NCA_BIN
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
STEP=${1:-all}
if [ "$STEP" = all ]; then
  if [ "${SKIP_CLUSTER:-}" != 1 ]; then
    "$LIVE" clean >"$OUT/clean.log" 2>&1
    "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -n 5 "$OUT/prepare.log"; exit 1; }
    "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -n 5 "$OUT/enroll.log"; exit 1; }
  fi
  sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
  uptime >"$OUT/uptime.txt"
  python3 "$HERE/check.py" setup >"$OUT/run.log" 2>&1 || { tail -n 20 "$OUT/run.log"; exit 1; }
  python3 "$HERE/check.py" product >>"$OUT/run.log" 2>&1
  python3 "$HERE/check.py" control >>"$OUT/run.log" 2>&1
  python3 "$HERE/check.py" collect >>"$OUT/run.log" 2>&1
  python3 "$HERE/analyze.py" "$OUT" >"$OUT/analysis.log" 2>&1
  echo "product analyze exit $?" >>"$OUT/uptime.txt"
  python3 "$HERE/analyze.py" "$OUT" --control >"$OUT/analysis-control.log" 2>&1
  echo "control analyze exit $? (1 is the expected result)" >>"$OUT/uptime.txt"
  uptime >>"$OUT/uptime.txt"
  tail -n 30 "$OUT/run.log" | cut -c1-500
  grep -c '"ok": true' "$OUT/analysis.log"; grep '"ok": false' "$OUT/analysis.log" | cut -c1-400
  grep '"ok": false' "$OUT/analysis-control.log" | cut -c1-300
  exit 0
fi
case $STEP in
  setup|product|rest|control|collect) python3 "$HERE/check.py" "$STEP" ;;
  analyze) python3 "$HERE/analyze.py" "$OUT" ;;
  analyze-control) python3 "$HERE/analyze.py" "$OUT" --control ;;
esac
