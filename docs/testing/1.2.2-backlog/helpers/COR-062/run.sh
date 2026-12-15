#!/usr/bin/env bash
# COR-062 live run. Usage: run.sh OUT_DIR      (NCA_BIN names the binary of the cluster; SKIP_CLUSTER=1 reuses a running cluster)
# For the control: ~/nca123/bin/live clean; NCA_BIN=~/nca123/rel/mut-COR-062 bash run.sh OUT_DIR
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor062} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.245} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
LOGS=$HOME/nca123/live-$LIVE_PREFIX-run
mkdir -p "$LOGS"
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" prepare >"$LOGS/prepare.log" 2>&1 || { tail -5 "$LOGS/prepare.log"; exit 1; }
  "$LIVE" enroll >"$LOGS/enroll.log" 2>&1 || { tail -5 "$LOGS/enroll.log"; exit 1; }
fi
# The image is built from the local python:3.14-slim-trixie and pushed to the fixture registry.
BUILD=$(mktemp -d)
cp "$HERE/image/w.py" "$HERE/image/Dockerfile" "$BUILD/"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
local_ref=$port/live/cor062:1
docker build -q -t "$local_ref" "$BUILD" >"$LOGS/build.log" 2>&1 || { cat "$LOGS/build.log"; exit 1; }
docker push "$local_ref" >>"$LOGS/build.log" 2>&1 || { tail "$LOGS/build.log"; exit 1; }
rm -rf "$BUILD"
for m in m1 m2 m3 m4; do
  docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/cor062:1" >>"$LOGS/build.log" 2>&1
done
docker rmi "$local_ref" >/dev/null 2>&1
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" >>"$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log" | cut -c1-900
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
