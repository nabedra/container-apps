#!/usr/bin/env bash
# A single nca machine and anonymous local registry mirroring busybox:stable.
# LIVE_PREFIX and LIVE_SUBNET_PREFIX must be unique for each concurrent record.
# up NCA_BIN WORK | down WORK. WORK holds the private API key and logs.
set -euo pipefail
: "${LIVE_PREFIX:?set LIVE_PREFIX}"
: "${LIVE_SUBNET_PREFIX:?set LIVE_SUBNET_PREFIX}"
SHARED=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SHARED/../../../.." && pwd)
HERE=$ROOT/scripts/live
ACTION=${1:?up or down}
if [ "$ACTION" = up ]; then
    NCA_BIN=${2:?candidate binary}
    WORK=${3:?private work directory}
else
    WORK=${2:?private work directory}
fi
umask 077
mkdir -p "$WORK"
LOG=$WORK/live.log
source "$HERE/lib.sh"
MACHINES=(m1)
LIVE_IMAGE=nca-live-machine:1
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000
IMAGE=$REGISTRY/live/busybox:stable
REG_NAME=$(ctr registry)

ready() {
    nca_on m1 machines | python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(0 if len(items)==1 and items[0]["state"]=="active" else 1)'
}

setup_one() {
    # Refuse existing containers/networks so cleanup only affects our fixture.
    if docker network inspect "$LIVE_NET" >/dev/null 2>&1 || docker container inspect "$(ctr m1)" >/dev/null 2>&1 ||
        docker container inspect "$REG_NAME" >/dev/null 2>&1 || docker volume inspect "$(ctr m1)-docker" >/dev/null 2>&1; then
        echo "Fixture prefix $LIVE_PREFIX already exists" >&2
        return 2
    fi
    docker image inspect "$LIVE_IMAGE" registry:2.8.3 busybox:stable >/dev/null
    test -x "$NCA_BIN"
    printf '%s %s\n' "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX" >"$WORK/fixture-owner"
    : >"$LOG"
    echo "Setting up one machine $LIVE_PREFIX at $(ip_of m1)"
    start_machines
    docker run -d --name "$REG_NAME" --network "$LIVE_NET" --ip "${REGISTRY%:*}" registry:2.8.3 >>"$LOG"
    wait_until 90 "inner docker on m1" inner_docker_up m1
    config=$(mx m1 cat /etc/docker/daemon.json | python3 -c 'import json,sys; data=json.load(sys.stdin); data["insecure-registries"]=[sys.argv[1]]; print(json.dumps(data))' "$REGISTRY")
    printf '%s\n' "$config" | mx m1 sh -c 'cat > /etc/docker/daemon.json'
    mx m1 systemctl restart docker >>"$LOG" 2>&1
    wait_until 90 "inner docker restarted" inner_docker_up m1
    wait_until 60 "registry" curl -fsS --noproxy '*' "http://$REGISTRY/v2/"
    docker save busybox:stable | mx m1 docker load >>"$LOG" 2>&1
    mx m1 docker tag busybox:stable "$IMAGE"
    mx m1 docker push "$IMAGE" >>"$LOG" 2>&1
    mx m1 docker rmi "$IMAGE" >>"$LOG" 2>&1
    docker cp "$NCA_BIN" "$(ctr m1):/usr/local/bin/nca"
    MX_TIMEOUT=180 nca_on m1 setup --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" >"$WORK/setup.json"
    python3 "$HERE/lj.py" get api_key <"$WORK/setup.json" >"$WORK/api_key"
    rm -f "$WORK/setup.json"
    wait_until 180 "one machine active" ready || { echo "Machine never became active" >&2; return 1; }
    echo "One machine active; registry $IMAGE"
    mx m1 /usr/local/bin/nca --version
    sha256sum "$NCA_BIN"
}

case "$ACTION" in
    up) setup_one ;;
    down)
        if [ ! -f "$WORK/fixture-owner" ] || [ "$(cat "$WORK/fixture-owner")" != "$LIVE_PREFIX $LIVE_SUBNET_PREFIX" ]; then
            echo "No owned fixture to clean up" >&2
            exit 0
        fi
        docker rm -f "$REG_NAME" >/dev/null 2>&1 || true
        teardown
        rm -f "$WORK/api_key" "$WORK/setup.json" "$WORK/fixture-owner"
        ;;
    *) echo "Use up NCA_BIN WORK or down WORK" >&2; exit 2 ;;
esac
