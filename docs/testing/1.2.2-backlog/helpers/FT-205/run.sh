#!/usr/bin/env bash
# FT-205 live run. Usage: run.sh OUT_DIR [driver trials options]     e.g.  run.sh /tmp/out
#                        run.sh OUT_DIR --variants b                 (the negative control, on the mutant cluster)
# Needs a cluster made with `~/nca123/bin/live prepare && ~/nca123/bin/live enroll` under the same
# LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (the binary of the cluster, also copied into the CLI container).
# Steps: setup (images t0..t40, the apps at t0, the job, the CLI container), the trials, the judgement.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft205} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-d5f7f1a8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime-run.txt"
[ -f "$OUT/state.json" ] || python3 -u "$HERE/driver.py" "$OUT" setup 2>&1 | tee "$OUT/setup.log"
python3 -u "$HERE/driver.py" "$OUT" trials "$@" 2>&1 | tee "$OUT/run.log"
uptime >>"$OUT/uptime-run.txt"
# FT205_BASELINE: the result directory whose attached trials give the bounds (the control uses the product run's)
python3 "$HERE/analyse.py" "$OUT" ${FT205_BASELINE:+--baseline "$FT205_BASELINE"} 2>&1 | tee "$OUT/summary.txt"
