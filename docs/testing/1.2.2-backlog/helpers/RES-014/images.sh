#!/usr/bin/env bash
# RES-014: build 34 small images from the local busybox:stable (one different layer of about 10 bytes each) and push
# them to the fixture registry, NOT to any machine: rollapp:01..30 (the 30 rollouts), steady:1, stopapp:1, job:1,
# operator:1. Needs LIVE_PREFIX. `images.sh clean` removes the host copies. Prints the registry host port.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
if [ "${1:-}" = clean ]; then
  docker image ls --format '{{.Repository}}:{{.Tag}}' | { grep -E "^$port/live/(rollapp|steady|stopapp|job|operator):" || true; } | xargs -r docker image rm >/dev/null
  exit 0
fi
build() { # repo tag
  local ref=$port/live/$1:$2
  docker build -q --pull=false --provenance=false --sbom=false --build-arg "N=$1-$2" -t "$ref" "$HERE/image" >/dev/null
  docker push -q "$ref" >/dev/null
}
for i in $(seq -w 1 30); do build rollapp "$i"; done
build steady 1; build stopapp 1; build job 1; build operator 1
echo "$port"
