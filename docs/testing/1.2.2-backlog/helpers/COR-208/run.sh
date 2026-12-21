#!/usr/bin/env bash
# COR-208 live run. Usage: run.sh OUT_DIR   (cluster must be up: live prepare && live enroll)
# Pushes python:3.11-slim-bookworm (local image store) to the cluster's fixture registry as live/py:3.11, and a copy with
# one more layer as live/py:3.11b (for the image change of the positive control), runs run.py (deploys, 9 steps, checks)
# and removes the pushed tags. run.py exits 1 when a required check fails. The key is never printed.
# C208_QUICK=1 shortens the waits (shake-out only).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor208} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
ref2=$port/live/py:3.11b
{
  docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref"
  printf 'FROM python:3.11-slim-bookworm\nRUN echo b > /marker\n' | docker build -q -t "$ref2" - && docker push "$ref2"
} >"$OUT/push.log" 2>&1
echo "push exit $?" >>"$OUT/uptime.txt"
nice -n 5 python3 "$HERE/run.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" "$ref2" >/dev/null 2>&1 || true
tail -n 60 "$OUT/run.log"
