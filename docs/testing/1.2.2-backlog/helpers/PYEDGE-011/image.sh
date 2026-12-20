#!/usr/bin/env bash
# PYEDGE-011: build the writer image from the local python:3.11-alpine, push it to the fixture registry and pull it
# on the four machines. Needs LIVE_PREFIX and LIVE_SUBNET_PREFIX. Prints the image reference the machines use.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
local_ref=$port/live/pyedge011:1
docker build -q -t "$local_ref" "$HERE/image" >/dev/null
docker push "$local_ref" >/dev/null
for m in m1 m2 m3 m4; do
  docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/pyedge011:1" >/dev/null
done
docker image rm "$local_ref" >/dev/null 2>&1 || true
echo "$LIVE_SUBNET_PREFIX.29:5000/live/pyedge011:1"
