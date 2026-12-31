#!/usr/bin/env bash
# The run.sh of both records builds with `COPY --chmod`, which Docker can do only with buildx. The test machines don't have it.
set -euo pipefail
docker buildx version 2>/dev/null && exit
sudo apt-get update -q >/dev/null
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker-buildx >/dev/null
docker buildx version
