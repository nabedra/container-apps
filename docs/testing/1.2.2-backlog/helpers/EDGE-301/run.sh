#!/usr/bin/env bash
# Runs check.py against the cluster made by up.sh. Usage: run.sh OUT_DIR [check.py options]
# Waits up to 30 minutes for a 1-minute load below 8 (the liveness part has bounds in time), records uptime
# at the start and the end. Env: WAIT_POLLS (30 s polls of that wait; 0 for a shake-out), SDK_SRC (default: this tree's sdk/python/src), LIVE_PREFIX, LIVE_SUBNET_PREFIX.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge301} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export PYTHONPATH=${SDK_SRC:-$(cd "$HERE/../../../../.." && pwd)/sdk/python/src}
export PYTHONDONTWRITEBYTECODE=1
OUT=$1
shift
mkdir -p "$OUT"
for _ in $(seq ${WAIT_POLLS:-60}); do
    awk '{exit !($1 < 8)}' /proc/loadavg && break
    sleep 30
done
uptime | tee "$OUT/uptime.txt"
work=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cut -d' ' -f1 "$work/candidate.sha256" >"$OUT/binary.sha256"
python3 "$HERE/check.py" "$OUT" "$@" 2>&1 | tee "$OUT/check.log"
status=${PIPESTATUS[0]}
uptime | tee -a "$OUT/uptime.txt"
echo "check exit $status" | tee "$OUT/exit.txt"
exit "$status"
