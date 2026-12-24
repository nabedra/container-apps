#!/usr/bin/env bash
# COR-317: build the handler image (python slim from the live fixture's client image + the SDK of this clone + handler.py), push it to
# the fixture registry and load it on every machine. The base image is the fixture's own (CLIENT_IMAGE of scripts/live/lib.sh), already in the
# local store after `live prepare`. Needs LIVE_PREFIX and LIVE_SUBNET_PREFIX. Prints the image reference as the machines pull it.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
BASE=$(bash -c 'source <(sed "s/\r$//" "$1/scripts/live/lib.sh"); printf %s "$CLIENT_IMAGE"' _ "$REPO")
ctx=$WORK/c317-image
rm -rf "$ctx"; mkdir -p "$ctx"
cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$ctx/nabedra_container_apps"
find "$ctx" -name __pycache__ -prune -exec rm -rf {} +
cp "$HERE/handler.py" "$ctx/handler.py"
printf 'FROM %s\nCOPY nabedra_container_apps /app/nabedra_container_apps\nENV PYTHONPATH=/app PYTHONUNBUFFERED=1\nCOPY handler.py /handler.py\n' "$BASE" >"$ctx/Dockerfile"
tag=$LIVE_PREFIX-c317-handler:1
docker build -q -t "$tag" "$ctx" >/dev/null
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
docker tag "$tag" "$port/live/c317-handler:1"
docker push -q "$port/live/c317-handler:1" >/dev/null
ref=$LIVE_SUBNET_PREFIX.29:5000/live/c317-handler:1
for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" docker pull -q "$ref" >/dev/null
done
echo "$ref $(docker image inspect -f '{{.Id}}' "$tag") base $BASE"
