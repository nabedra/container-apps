#!/usr/bin/env bash
# SEC-018 live run. Usage: run.sh OUT_DIR tcp|udp [REPS]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; ~/nca123/bin/live enroll
# Pushes python:3.11-slim-bookworm (from the local image store) to the cluster's fixture registry as live/py:3.11, runs
# check.py (deploys a, b, c, repeats the removal REPS times, judges) and removes the pushed tag and the apps.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec018} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
PROTO=${2:?tcp or udp}
REPS=${3:-10}
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/check.py" "$OUT" "$PROTO" "$REPS" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
tail -n 30 "$OUT/run.log"
