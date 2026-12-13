#!/usr/bin/env bash
# Build a container for the SDK event sample from the local cache and source tree.
set -euo pipefail
fixture=${LIVE_PREFIX:-nca-v3batch}
subnet=${LIVE_SUBNET_PREFIX:-172.31.237}
test "$fixture" = nca-v3batch
test "$subnet" = 172.31.237
work=${LIVE_WORK:-/tmp/$fixture}/vrun003
umask 077
mkdir -p "$work"
host=$(docker port "$fixture-registry" 5000/tcp)
docker image inspect python:3.11-slim-bookworm >/dev/null
docker build --network none --pull=false -t "$host/live/event-python:vrun003" -f - sdk/python/src <<'DOCKERFILE'
FROM python:3.11-slim-bookworm
COPY nabedra_container_apps /event-sdk/nabedra_container_apps
ENV PYTHONPATH=/event-sdk
DOCKERFILE
docker push "$host/live/event-python:vrun003"
digest=$(docker image inspect "$host/live/event-python:vrun003" --format '{{index .RepoDigests 0}}')
printf '%s\n' "$subnet.29:5000/live/event-python@${digest##*@}" >"$work/image"
for m in m1 m2 m3 m4; do
    docker exec "$fixture-$m" docker pull "$(cat "$work/image")"
done
