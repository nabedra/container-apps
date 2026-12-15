#!/usr/bin/env bash
# COR-089 live run. Usage: run.sh OUT_DIR
# The cluster must be up (live prepare && live enroll), the NFS server container `$LIVE_PREFIX-nfs` running
# on the cluster's network at $LIVE_SUBNET_PREFIX.40 (nfs-up.sh), nfs-common on the machines, and the two
# images pushed (build-images.sh). COR089_LABEL names the build (product or mutant).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor089} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
python3 "$HERE/collect.py" "$OUT" 2>&1 | tee "$OUT/collect.log"
echo "collect exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/analyze.log"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
