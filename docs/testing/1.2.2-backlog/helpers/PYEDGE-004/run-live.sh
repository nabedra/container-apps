#!/usr/bin/env bash
# PYEDGE-004: the live part alone (a cluster of 3 controllers and a worker, then removed). run.sh runs it after the
# scripted part; this is the same commands, used to rerun that part once after the L4 correction.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyedge004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t11}
export NCA_BIN=${NCA_BIN:-/home/dev/nca123/rel/nca-99c364ed}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYEDGE-004
RAW=$REPO/.run/pyedge004-raw
PY=${PY:-python3.11}
LIVE=~/nca123/bin/live
mkdir -p "$OUT" "$RAW"
cleanup() { "$LIVE" clean >>"$RAW/clean.log" 2>&1; }
trap cleanup EXIT
{ echo "commit $(git -C "$REPO" rev-parse HEAD)"; echo "uptime at the start:$(uptime)"; echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -c1-16)"; } >"$OUT/environment-live.txt"
{ "$LIVE" prepare && "$LIVE" enroll; } >"$RAW/cluster-up.log" 2>&1 || { echo "cluster did not come up"; tail -5 "$RAW/cluster-up.log"; exit 2; }
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
"$LIVE" cli m1 version 2>&1 | head -3 >"$OUT/cluster-version.txt"
"$PY" "$HERE/live_check.py" --out "$OUT" >"$OUT/live.stdout" 2>&1
echo "live exit $?" | tee -a "$OUT/environment-live.txt"; tail -1 "$OUT/live.stdout"
echo "uptime at the end:$(uptime)" | tee -a "$OUT/environment-live.txt"
