#!/usr/bin/env bash
# RES-020: the measurement on the cluster `up.sh` made, then the judgement. Run it under ~/nca123/locks/timed.lock.
#   LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. bash run.sh OUTDIR
# It waits for a 1-minute load below 8 (30 s steps, 30 minutes at most) first.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?output directory}")"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
waited=0
while awk '{exit !($1 >= 8)}' /proc/loadavg && [ "$waited" -lt 1800 ]; do
    sleep 30
    waited=$((waited + 30))
done
echo "quiet-load wait ${waited} s; start $(date -u +%FT%TZ); $(uptime)" | tee "$OUT/run.log"
python3 "$HERE/measure.py" "$OUT" 2>&1 | tee -a "$OUT/run.log"
rc=${PIPESTATUS[0]}
echo "measure exit $rc; end $(date -u +%FT%TZ); $(uptime)" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
exit "${PIPESTATUS[0]}"
