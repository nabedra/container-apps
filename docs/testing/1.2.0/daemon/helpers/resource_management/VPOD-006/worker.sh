#!/usr/bin/env bash
# Give the drain tests a disposable worker without draining a shared machine.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$here/../../shared/live.sh"
[[ $LIVE_PREFIX == nca-v3check && $LIVE_SUBNET_PREFIX == 172.31.238 ]]

case ${1:-} in
    prepare)
        bash "$here/../../jobs/VRUN-005/prepare-m5.sh"
        docker save "$CADDY_IMAGE" "$RESOLVER_IMAGE" | mx m5 docker load >>"$LOG"
        mx m5 docker pull "$REGISTRY/live/python:3.11" >>"$LOG" 2>&1
        join_machine m5 m2 worker
        ;;
    clean)
        id=$(nca_on m2 machines | python3 -c \
            'import json,sys; print(next((m["id"] for m in json.load(sys.stdin)["items"] if m["address"] == sys.argv[1]), ""))' \
            "$(ip_of m5):7400")
        if [ -n "$id" ]; then
            nca_on m2 machine remove "$id" >>"$LOG"
        fi
        docker rm -f "$(ctr m5)" >/dev/null
        docker volume rm "$(ctr m5)-docker" >/dev/null
        ;;
    *)
        printf 'Usage: %s prepare|clean\n' "$0" >&2
        exit 2
        ;;
esac
