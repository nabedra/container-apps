#!/usr/bin/env bash
# One more disposable machine for the VDEP-006 join check: starts `m5` (or `m6`) next to the
# fixture of LIVE_PREFIX, installs the pinned binary, and leaves it uninitialised so the helper
# can join it with a seeded join token. `down` removes the container and its volume.
# Usage: LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... extra_machine.sh m5 up|down
set -euo pipefail

HELPERS=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../shared" && pwd)
ROOT=$(cd "$HELPERS/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
LIVE_PREFIX=${LIVE_PREFIX:?set LIVE_PREFIX}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?set LIVE_SUBNET_PREFIX}
WORK=${LIVE_WORK:-${TMPDIR:-/tmp}/$LIVE_PREFIX}
LOG=$WORK/fixture.log
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000

# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGE=${LIVE_BASE_IMAGE:-nca-live-machine:1}
LIVE_IMAGES=("$CADDY_IMAGE" "$RESOLVER_IMAGE")
name=${1:?machine name m5 or m6}
MACHINES=("$name")

case ${2:-up} in
up)
    test -x "$WORK/nca"
    start_machines
    docker_config=$(mx "$name" cat /etc/docker/daemon.json |
        python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
    printf '%s\n' "$docker_config" | mx "$name" sh -ec 'cat > /etc/docker/daemon.json'
    mx "$name" systemctl restart docker
    wait_until 90 "inner Docker on $name" inner_docker_up "$name"
    docker save -o "$WORK/images-$name.tar" "${LIVE_IMAGES[@]}"
    mx "$name" docker load <"$WORK/images-$name.tar" >>"$LOG"
    rm -f "$WORK/images-$name.tar"
    mx "$name" docker pull "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1
    docker cp "$WORK/nca" "$(ctr "$name"):/usr/local/bin/nca"
    mx "$name" nca install >>"$LOG"
    wait_until 60 "NCA socket on $name" mx "$name" test -S /run/nca/nca.sock
    printf 'Started %s, uninitialised, at %s\n' "$name" "$(ip_of "$name")"
    ;;
down)
    docker rm -f "$(ctr "$name")" >/dev/null 2>&1 || true
    docker volume rm "$(ctr "$name")-docker" >/dev/null 2>&1 || true
    printf 'Removed %s\n' "$name"
    ;;
*) printf 'usage: %s m5|m6 up|down\n' "$0" >&2; exit 2 ;;
esac
