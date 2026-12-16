#!/usr/bin/env bash
# COR-082 live run. Usage: run.sh OUT_DIR [--control]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; bash enroll.sh
# Makes two images of python:3.11-slim-bookworm that differ in one baked-in variable (BACKEND_VERSION=v1 / v2) and
# pushes them to the cluster's fixture registry as live/cor082:v1 and :v2, starts the clients c1 (<subnet>.41) and
# c2 (<subnet>.42) on the fixture network, runs run.py (3 runs of an update from v1 to v2, or 1 with --control)
# and removes the clients and the images it made. run.py exits 1 when a check fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor082} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
NET=$LIVE_PREFIX-net
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
for c in c1 c2; do
  n=${c#c}
  docker rm -f "$LIVE_PREFIX-$c" >/dev/null 2>&1
  docker run -d --name "$LIVE_PREFIX-$c" --network "$NET" --ip "$LIVE_SUBNET_PREFIX.4$n" --cpus 1 --memory 256m \
    python:3.11-slim-bookworm sleep infinity >/dev/null || exit 3
  docker cp "$HERE/client.py" "$LIVE_PREFIX-$c:/client.py"
done
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
: >"$OUT/push.log"
for v in v1 v2; do
  ref=$port/live/cor082:$v
  cid=$(docker create python:3.11-slim-bookworm) && docker commit -c "ENV BACKEND_VERSION=$v" "$cid" "$ref" >>"$OUT/push.log" 2>&1
  docker rm "$cid" >/dev/null
  docker push "$ref" >>"$OUT/push.log" 2>&1
done
python3 "$HERE/run.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
for v in v1 v2; do docker image rm "$port/live/cor082:$v" >/dev/null 2>&1 || true; done
docker rm -f "$LIVE_PREFIX-c1" "$LIVE_PREFIX-c2" >/dev/null 2>&1 || true
tail -n 40 "$OUT/run.log"
