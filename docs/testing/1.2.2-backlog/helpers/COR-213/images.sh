#!/usr/bin/env bash
# COR-213: the two images (the same server, MODE baked in), pushed to the fixture registry and pulled by m1 to m3.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
for mode in exit2 ignore; do
    ref=$port/live/cor213-$mode:1
    printf 'FROM python:3.11-alpine\nCOPY srv.py /srv.py\nENV MODE=%s\nEXPOSE 8080\nCMD ["python", "/srv.py"]\n' "$mode" |
        docker build -q --pull=false -t "$ref" -f - "$HERE"
    docker push -q "$ref" >/dev/null
    docker image rm "$ref" >/dev/null
    for m in m1 m2 m3; do
        docker exec "$LIVE_PREFIX-$m" docker pull -q "$LIVE_SUBNET_PREFIX.29:5000/live/cor213-$mode:1" >/dev/null
    done
    echo "image cor213-$mode:1 on m1 m2 m3"
done
