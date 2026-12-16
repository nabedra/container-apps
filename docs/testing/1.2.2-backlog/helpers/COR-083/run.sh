#!/usr/bin/env bash
# COR-083 live run. Usage: run.sh OUT_DIR
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; bash enroll.sh
# Starts two client containers (python:3.11-slim-bookworm, no nca, no daemon) at <subnet>.41 and .42 on the
# fixture network, pushes python:3.11-slim-bookworm to the cluster's fixture registry as live/py:3.11, runs
# run.py and removes the clients and the pushed tag. run.py exits 1 when a check fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor083} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.244} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
NET=$LIVE_PREFIX-net
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
for c in c1 c2; do
  n=${c#c}
  docker rm -f "$LIVE_PREFIX-$c" >/dev/null 2>&1
  docker run -d --name "$LIVE_PREFIX-$c" --network "$NET" --ip "$LIVE_SUBNET_PREFIX.4$n" --cpus 0.5 --memory 256m \
    python:3.11-slim-bookworm sleep infinity >/dev/null || exit 3
  docker cp "$HERE/client.py" "$LIVE_PREFIX-$c:/client.py"
done
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
docker rm -f "$LIVE_PREFIX-c1" "$LIVE_PREFIX-c2" >/dev/null 2>&1 || true
tail -n 60 "$OUT/run.log"
