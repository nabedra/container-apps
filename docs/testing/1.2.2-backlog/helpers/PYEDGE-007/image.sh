#!/usr/bin/env bash
# Builds the reader image from the local python:3.14-slim-trixie, pushes it to the cluster's fixture registry and
# pulls it on the four machines. Needs LIVE_PREFIX and LIVE_SUBNET_PREFIX. Prints the reference the machines use.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
local_ref=$port/live/pyedge007:1
docker build -q -t "$local_ref" "$HERE/image" >/dev/null
docker push "$local_ref" >/dev/null
for m in m1 m2 m3 m4; do
  docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/pyedge007:1" >/dev/null
done
echo "$LIVE_SUBNET_PREFIX.29:5000/live/pyedge007:1"
