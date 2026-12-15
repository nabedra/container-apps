#!/usr/bin/env bash
# EDGE-032 live run. Usage: run.sh   (needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE; SKIP_CLUSTER=1 reuses a running cluster)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge032} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/out
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
fi
# The image is built from the local python:3.14-slim-trixie and pushed to the fixture registry.
BUILD=$(mktemp -d)
cp "$HERE/gen.py" "$HERE/image/w.py" "$HERE/image/Dockerfile" "$BUILD/"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
local_ref=$port/live/edge032:2
docker build -q -t "$local_ref" "$BUILD" >"$OUT/build.log" 2>&1 || { cat "$OUT/build.log"; exit 1; }
docker push "$local_ref" >>"$OUT/build.log" 2>&1 || { tail "$OUT/build.log"; exit 1; }
rm -rf "$BUILD"
for m in m1 m2 m3 m4; do
  docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/edge032:2" >>"$OUT/build.log" 2>&1
done
uptime >"$OUT/uptime.txt"
python3 "$HERE/check.py" "$LIVE_SUBNET_PREFIX.29:5000/live/edge032:2" "$OUT" 2>&1 | tee "$OUT/check.log" | cut -c1-600
echo "exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
