#!/usr/bin/env bash
# COR-318: build the two images (the fixture's client image plus web.py and handler.py; the second differs by one ENV, so it has another
# digest), push them to the fixture registry and pull them on every machine. Needs LIVE_PREFIX and LIVE_SUBNET_PREFIX.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
BASE=$(bash -c 'source <(sed "s/\r$//" "$1/scripts/live/lib.sh"); printf %s "$CLIENT_IMAGE"' _ "$REPO")
ctx=$WORK/c318-image
rm -rf "$ctx"; mkdir -p "$ctx"
cp "$HERE/web.py" "$HERE/handler.py" "$ctx/"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
for n in 1 2; do
    printf 'FROM %s\nENV PYTHONUNBUFFERED=1 C318_IMAGE=%s\nCOPY web.py handler.py /\n' "$BASE" "$n" >"$ctx/Dockerfile"
    tag=$LIVE_PREFIX-c318:$n
    docker build -q -t "$tag" "$ctx" >/dev/null
    docker tag "$tag" "$port/live/c318:$n"
    docker push -q "$port/live/c318:$n" >/dev/null
    for m in m1 m2 m3 m4; do
        docker exec "$LIVE_PREFIX-$m" docker pull -q "$LIVE_SUBNET_PREFIX.29:5000/live/c318:$n" >/dev/null
    done
    echo "live/c318:$n $(docker image inspect -f '{{.Id}}' "$tag") base $BASE"
    docker image rm "$port/live/c318:$n" "$tag" >/dev/null
done
