#!/usr/bin/env bash
# EDGE-026 live run. Usage: run.sh OUT_DIR [all|start|finish] [check.py arguments...]
# The cluster must be up (live prepare && live enroll). `all` takes about 36 minutes, 30 of them waiting; `start` and
# `finish` are the same check in two commands, for a shell that limits how long one command may run.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Writes only below OUT_DIR. Exits non-zero when a required check fails. Prints no key and no secret value.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge026} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
export PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
PHASE=${2:-all}
shift 2 2>/dev/null || shift $#
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
echo "$PHASE start $(uptime)" >>"$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT" --phase "$PHASE" "$@" 2>&1 | tee -a "$OUT/stdout.log"
rc=${PIPESTATUS[0]}
echo "$PHASE end $(uptime)" >>"$OUT/uptime.txt"
echo "check exit $rc" >>"$OUT/uptime.txt"
exit "$rc"
