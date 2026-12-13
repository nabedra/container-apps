#!/usr/bin/env bash
# Boot one temporary controller in the dedicated responder fixture.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$here/../../shared/live.sh"

[[ $LIVE_PREFIX == nca-v3check && $LIVE_SUBNET_PREFIX == 172.31.238 ]]
docker image inspect "$LIVE_IMAGE" >/dev/null
docker network inspect "$LIVE_NET" >/dev/null
if docker container inspect "$(ctr m5)" >/dev/null 2>&1 ||
   docker volume inspect "$(ctr m5)-docker" >/dev/null 2>&1; then
    printf 'Temporary controller names already in use\n' >&2
    exit 1
fi

MACHINES=(m5)
start_machines
wait_until 60 "m5 inner Docker" inner_docker_up m5
config=$(mx m5 cat /etc/docker/daemon.json |
    python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
printf '%s\n' "$config" | mx m5 sh -ec 'cat > /etc/docker/daemon.json'
mx m5 systemctl restart docker
wait_until 60 "m5 inner Docker after registry configuration" inner_docker_up m5
docker cp "$WORK/nca" "$(ctr m5):/usr/local/bin/nca"
mx m5 nca install >>"$LOG"
wait_until 60 "m5 uninitialized socket" mx m5 test -S /run/nca/nca.sock
