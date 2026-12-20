#!/usr/bin/env bash
# REC-009: run.sh measure|seeds OUT_DIR   (the cluster of up.sh must be up; see the note for the whole sequence)
# env: LIVE_PREFIX LIVE_SUBNET_PREFIX (defaults of this record), REC009_LABEL product|mutant, REC009_N, REC009_FIRST, REC009_TYPES,
#      REC009_LANES, REC009_BOUND_FILE
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t17}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
MODE=${1:?usage: run.sh measure|seeds OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh measure|seeds OUT_DIR}")
mkdir -p "$OUT"
export PYTHONPATH=$REPO/sdk/python/src
{
    echo "mode $MODE label ${REC009_LABEL:-product}"; echo "commit $(git -C "$REPO" rev-parse HEAD)"; uptime
    echo "C: free bytes $(df -B1 --output=avail /mnt/c | tail -1)"; python3 --version
} >"$OUT/env.txt" 2>&1
python3 "$HERE/check.py" "$MODE" "$OUT" 2>&1 | tee -a "$OUT/check.log"
rc=${PIPESTATUS[0]}
{ echo "check exit $rc"; uptime; } >>"$OUT/env.txt"
exit "$rc"
