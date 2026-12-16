#!/usr/bin/env bash
# COR-081 live run. Usage: run.sh OUT_DIR
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; bash ../COR-079/enroll.sh
# Pushes python:3.11-slim-bookworm (from the local image store) to the cluster's fixture registry as live/py:3.11,
# runs run.py (deploy, load, steps, copy of the leader's log rows), removes the pushed tag, then analyze.py
# (exits 1 when a check fails).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor081} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.244} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" >"$OUT/run.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
tail -n 25 "$OUT/run.log"
python3 "$HERE/analyze.py" "$OUT" >"$OUT/analyze.log" 2>&1
echo "analyze exit $?" >>"$OUT/uptime.txt"
cat "$OUT/analyze.log"
