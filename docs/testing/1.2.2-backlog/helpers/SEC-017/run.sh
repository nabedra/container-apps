#!/usr/bin/env bash
# SEC-017 live run. The cluster comes from up.sh (three machines, /29 pod blocks).
# Usage: run.sh CASE OUT_DIR      CASE: stale | cut | leader | spare   (see run.py)
# Set NCA_BIN as for up.sh so the record names the binary; LIVE_PREFIX/LIVE_SUBNET_PREFIX/LIVE_CLONE default to this record's.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CASE=${1:?case}
OUT=$(realpath -m "${2:?out dir}")
mkdir -p "$OUT/$CASE"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
{
    echo "docker $(docker version --format '{{.Server.Version}}'); $(python3 --version); case $CASE"
    uptime
} | tee "$OUT/$CASE/run.log"
python3 "$HERE/run.py" "$CASE" "$OUT" 2>&1 | tee -a "$OUT/$CASE/run.log"
echo "run exit ${PIPESTATUS[0]}" | tee -a "$OUT/$CASE/run.log"
uptime | tee -a "$OUT/$CASE/run.log"
