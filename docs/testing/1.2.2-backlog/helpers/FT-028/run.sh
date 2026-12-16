#!/usr/bin/env bash
# FT-028. Usage: run.sh OUTDIR product|control   (the cluster must be up: ./up.sh)
#   product: setup, five crash repetitions (each followed by a reset), then the cut repetition (reported apart)
#   control: setup, one crash repetition (run it on a cluster whose daemons are the mutant binary)
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft028} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
OUT=$(realpath -m "${1:?out dir}"); MODE=${2:?product|control}
mkdir -p "$OUT"
{ date -u; uptime; } >"$OUT/uptime-start.txt"
python3 "$HERE/run.py" setup 2>&1 | tee "$OUT/setup.log" || exit 2
if [ "$MODE" = product ]; then
  for i in 1 2 3 4 5; do
    python3 "$HERE/run.py" rep "$OUT" "crash-$i" crash 2>&1 | tee -a "$OUT/run.log"
    python3 "$HERE/run.py" reset crash 2>&1 | tee -a "$OUT/run.log"
  done
  python3 "$HERE/run.py" rep "$OUT" cut-6 cut 2>&1 | tee -a "$OUT/run.log"
else
  python3 "$HERE/run.py" rep "$OUT" control-1 crash 2>&1 | tee -a "$OUT/run.log"
fi
{ date -u; uptime; } >"$OUT/uptime-end.txt"
python3 "$HERE/analyse.py" "$OUT" 2>&1 | tee "$OUT/analyse.log"
