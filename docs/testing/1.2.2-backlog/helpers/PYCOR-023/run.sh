#!/usr/bin/env bash
# PYCOR-023: extract the names from the documents, build and install the wheel, probe it in fresh interpreters, run
# the negative control, and (live) make real calls on four Docker machines with the installed wheel.
# Usage: bash run.sh [offline]      offline: skip the cluster and the live part
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster,
# KEEP_CLUSTER=1 leaves it up. Needs ~/nca123/venv with `build`, python3 = 3.14.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$HERE/../../evidence/assets/PYCOR-023"
mkdir -p "$OUT"
if [ "${1:-}" = offline ]; then
  python3 "$HERE/check.py" --out "$OUT"
  echo "exit code $?"
  exit 0
fi
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor023} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t12}
LIVE=$HOME/nca123/bin/live
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
fi
uptime >"$OUT/uptime.txt"
python3 "$HERE/check.py" --out "$OUT" --live
status=$?
uptime >>"$OUT/uptime.txt"
if [ "${KEEP_CLUSTER:-}" != 1 ]; then "$LIVE" clean >"$OUT/clean.log" 2>&1; fi
echo "exit code $status"
