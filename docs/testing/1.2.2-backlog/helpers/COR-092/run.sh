#!/usr/bin/env bash
# COR-092 live run. Usage: run.sh OUT_DIR [check.py arguments...]
# The cluster must be up (live prepare && live enroll). Waits for a 1-minute load below 8 (up to 30 minutes) first.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Writes only below OUT_DIR. Exits non-zero when a required check fails. Prints no key.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor092} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
export PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
waited=0
while awk '{ exit !($1 >= 8) }' /proc/loadavg && [ "$waited" -lt 1800 ]; do sleep 30; waited=$((waited + 30)); done
echo "waited ${waited} s for a load below 8" >>"$OUT/uptime.txt"
echo "start $(uptime)" >>"$OUT/uptime.txt"
for m in m1 m2 m3 m4; do
    echo "$m $(docker exec "$LIVE_PREFIX-$m" sh -c 'nca --version; sha256sum /usr/local/bin/nca')" | tr '\n' ' ' >>"$OUT/binary.txt"
    echo >>"$OUT/binary.txt"
done
python3 "$HERE/check.py" "$OUT" "$@" 2>&1 | tee -a "$OUT/stdout.log"
rc=${PIPESTATUS[0]}
echo "end $(uptime)" >>"$OUT/uptime.txt"
echo "check exit $rc" >>"$OUT/uptime.txt"
exit "$rc"
