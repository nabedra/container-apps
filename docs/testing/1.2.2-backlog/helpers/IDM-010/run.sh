#!/usr/bin/env bash
# IDM-010 live run. Usage: run.sh product|mutant RAW_DIR
#   product: the cluster made by up.sh with ~/nca123/rel/nca-acee3f27;  mutant: with ~/nca123/rel/mut-IDM-010 (built from
#   record-every-report.patch with ~/nca123/bin/mutant, ref acee3f27).
# Part A (50 seeds), then part B (resync 5 s, 300 s). The cluster is made by the caller (up.sh) and not removed here.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm010} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t12}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${2:?raw dir}")
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" >"$OUT/binary.sha256"
python3 "$HERE/run.py" A "$OUT" >"$OUT/run-A.stdout" 2>&1
echo "run.py A exit $?" >>"$OUT/uptime.txt"; uptime >>"$OUT/uptime.txt"
python3 "$HERE/run.py" B "$OUT" >"$OUT/run-B.stdout" 2>&1
echo "run.py B exit $?" >>"$OUT/uptime.txt"; uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyse.py" "$OUT" >"$OUT/analyse.stdout" 2>&1
echo "analyse.py exit $?" >>"$OUT/uptime.txt"
tail -n 5 "$OUT/run-A.stdout" | cut -c1-200
head -80 "$OUT/analyse.stdout"
