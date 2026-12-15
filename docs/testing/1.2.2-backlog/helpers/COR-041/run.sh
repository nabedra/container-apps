#!/usr/bin/env bash
# COR-041 live run. Usage: run.sh [product|mutant]   (mutant: ~/nca123/rel/mut-COR-041 is the daemon)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor041} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:-product}
OUT=$HERE/out-$MODE
mkdir -p "$OUT"
[ "$MODE" = mutant ] && export NCA_BIN=$HOME/nca123/rel/mut-COR-041
LIVE=$HOME/nca123/bin/live
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
fi
# The image is built from the local python:3.14-slim-trixie and pushed to the fixture registry.
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
local_ref=$port/live/cor041:1
docker build -q -t "$local_ref" "$HERE/image" >"$OUT/build.log" 2>&1 || { cat "$OUT/build.log"; exit 1; }
docker push "$local_ref" >>"$OUT/build.log" 2>&1 || { tail "$OUT/build.log"; exit 1; }
docker image inspect "$local_ref" --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}} {{json .Config.Env}}' >"$OUT/image-config.txt"
for m in m1 m2 m3 m4; do
  docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/cor041:1" >>"$OUT/build.log" 2>&1
done
uptime >"$OUT/uptime.txt"
"$LIVE" client m2 python3 - "$LIVE_SUBNET_PREFIX.29:5000/live/cor041:1" <"$HERE/check.py" >"$OUT/run.log" 2>&1
echo "exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
grep -v '^RAW ' "$OUT/run.log" | cut -c1-700
