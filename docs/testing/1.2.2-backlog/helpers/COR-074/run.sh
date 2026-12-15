#!/usr/bin/env bash
# COR-074 live run. Usage: run.sh OUT_DIR    (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE; NCA_BIN names the binary of the cluster.
# Pushes python:3.11-alpine (already on the host) into the fixture registry as the querier image,
# runs run.py (sequence, polls, events, captures), then analyze.py.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor074} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
qimg="${ref%busybox:stable}python:alpine"
docker tag python:3.11-alpine "$qimg"
docker push "$qimg" >/dev/null
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/analyze.log"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
docker image rm "$qimg" >/dev/null 2>&1 || true
