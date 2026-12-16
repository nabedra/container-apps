#!/usr/bin/env bash
# COR-071 live run. Usage: run.sh OUT_DIR product|control
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; ~/nca123/bin/live enroll
# Pushes python:3.11-slim-bookworm (from the local image store) to the cluster's fixture registry as live/py:3.11, runs
# run.py (deploy, exchanges, checks) and removes the pushed tag. run.py exits 1 when a check fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor071} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" "$MODE" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
tail -n 60 "$OUT/run.log"
