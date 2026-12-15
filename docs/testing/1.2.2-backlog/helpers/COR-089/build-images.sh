#!/usr/bin/env bash
# COR-089: two images made from the busybox the fixture already has, each holding /data/image-file,
# pushed to the cluster's fixture registry. `root`: default user root. `nonroot`: USER 1000:1000, and
# /data and its file belong to 1000. Usage: build-images.sh   (LIVE_PREFIX and LIVE_SUBNET_PREFIX set)
set -euo pipefail
PREFIX=${LIVE_PREFIX:?}
PUSH=$(docker port "$PREFIX-registry" 5000/tcp)
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
cat >"$dir/Dockerfile.root" <<'EOF'
FROM busybox:stable
RUN mkdir -p /data && echo "image content at /data/image-file" > /data/image-file && echo "image content at /elsewhere" > /elsewhere
EOF
cat >"$dir/Dockerfile.nonroot" <<'EOF'
FROM busybox:stable
RUN mkdir -p /data && echo "image content at /data/image-file" > /data/image-file && echo "image content at /elsewhere" > /elsewhere && chown -R 1000:1000 /data
USER 1000:1000
EOF
for v in root nonroot; do
  tag=$PUSH/live/cor089:$v
  docker build -q -f "$dir/Dockerfile.$v" -t "$tag" "$dir" >/dev/null
  docker push -q "$tag" >/dev/null
  echo "$tag $(docker image inspect -f '{{.Id}}' "$tag")"
done
