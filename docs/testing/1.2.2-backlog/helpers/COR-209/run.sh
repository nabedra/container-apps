#!/usr/bin/env bash
# COR-209 live run. Usage: run.sh OUT_DIR [product|control]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; ~/nca123/bin/live enroll
# Pushes python:3.11-slim-bookworm (local image store) to the cluster's fixture registry as live/py:3.11 (the
# client pod: it has getent and python), runs run.py (deploy, checks, names and timing, judged by judge.py) and
# removes the pushed tag. run.py exits 1 when a required check fails. The key is never printed.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor209} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t16}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
# load gate: the timing bound is 5 s, so wait (up to 15 minutes, 30 s steps) for a one-minute load of 14 or less
for _ in $(seq 30); do
    l=$(cut -d' ' -f1 /proc/loadavg); [ "${l%.*}" -le 14 ] && break
    echo "load gate: $l" >>"$OUT/uptime.txt"; sleep 30
done
uptime >>"$OUT/uptime.txt"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" "$MODE" >"$OUT/run.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
tail -n 80 "$OUT/run.log"
