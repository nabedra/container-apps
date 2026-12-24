#!/usr/bin/env bash
# Puts on the runner the images that `live prepare` (docs/testing/1.2.0/daemon/helpers/shared/live.sh)
# expects in the local store: the machine image nca-live-machine:1 built from the product's
# scripts/live/Dockerfile.machine, and the public images named by the product's scripts/live/lib.sh
# plus the two that live.sh names itself. The Caddy and CoreDNS images are for clusters that start on 1.2.5
# or older: the fixtures of those versions look for them here. A cluster of 1.2.6 never gets them.
# Usage: images.sh PRODUCT_ROOT
set -euo pipefail
product=$(realpath "$1")
cd "$product"

# The image names as the product's lib.sh sets them (sourced in a subshell; it defines functions only).
mapfile -t images < <(bash -c 'source <(sed "s/\r$//" scripts/live/lib.sh)
  printf "%s\n" "$CLIENT_IMAGE" "$CADDY_IMAGE" "$RESOLVER_IMAGE" "${LIVE_IMAGES[@]}"')
images+=(registry:2.8.3 busybox:stable)

docker build -q -t nca-live-machine:1 --build-arg DOCKER_ENGINE_PACKAGE=docker.io \
  -f scripts/live/Dockerfile.machine scripts/live >/dev/null &
build=$!
pull() {
  local attempt
  for attempt in 1 2 3; do
    if timeout 300 docker pull -q "$1" >/dev/null; then return 0; fi
    sleep $((attempt * 5))
  done
  printf 'could not pull %s\n' "$1" >&2
  return 1
}
export -f pull
printf '%s\n' "${images[@]}" | sort -u | xargs -P 4 -I{} bash -c 'pull "$1"' _ {}
wait "$build"
docker image ls --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}'
