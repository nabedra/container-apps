#!/usr/bin/env bash
# SEC-044 live run. Usage: run.sh OUT_DIR [LABEL]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN LIVE_MACHINES=3; ~/nca123/bin/live prepare; bash enroll.sh
# Pushes python:3.11-slim-bookworm (from the local image store) to the cluster's fixture registry as live/py:3.11, runs
# run.py (deploy, captures, flows, restarts, rotation, authorization checks) and removes the pushed tag.
# run.py exits 1 when a check fails. LABEL (default product) names the run; the mutant run uses `mutant`.
set -uo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
export SEC044_LABEL=${2:-product}
mkdir -p "$OUT"
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$LIVE_WORK/nca" >"$OUT/binary.sha256" 2>&1
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
tail -n 60 "$OUT/run.log"
