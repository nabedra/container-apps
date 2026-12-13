#!/usr/bin/env bash
# Only owns the disposable VPOD-002 machines. Run from Linux/WSL.
set -euo pipefail

HELPER_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HELPER_DIR/../../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-v3cpu
export LIVE_SUBNET_PREFIX=172.31.231
export LIVE_WORK=/tmp/$LIVE_PREFIX
LIVE_MACHINES=3
LIVE_MEMORY=2g
WORK=$LIVE_WORK
LOG=$WORK/fixture.log
KEY_FILE=$WORK/api_key
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000
NCA_BIN=${NCA_BIN:-$HOME/.cache/nca120-cargo/release/nca}

# lib.sh may have CRLF line endings in Windows worktrees.
source <(sed 's/\r$//' "$HERE/lib.sh")
MACHINES=(m1 m2)
LIVE_IMAGE=nca-live-machine:1

bootstrap() {
    docker image inspect "$LIVE_IMAGE" "$CADDY_IMAGE" "$RESOLVER_IMAGE" \
        registry:2.8.3 busybox:stable >/dev/null
    test -z "$(docker ps -a --filter "name=^/${LIVE_PREFIX}-" -q)"
    test -z "$(docker volume ls --filter "name=^${LIVE_PREFIX}-" -q)"
    ! docker network inspect "$LIVE_NET" >/dev/null 2>&1
    ! ip -4 route show exact "$LIVE_SUBNET_PREFIX.0/24" | grep -q .
    [[ $(cat /sys/fs/cgroup/cpuset.cpus.effective) == 0-15 ]]

    umask 077
    mkdir -m 700 "$WORK"
    touch "$WORK/fixture-owned" "$LOG"
    docker network create --internal --subnet "$LIVE_SUBNET_PREFIX.0/24" \
        --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG"
    MACHINES=(m1)
    LIVE_CPUS=2 LIVE_RUN_EXTRA='--pull=never --cpuset-cpus=0-14' start_machines
    MACHINES=(m2)
    LIVE_CPUS=1 LIVE_RUN_EXTRA='--pull=never --cpuset-cpus=15' start_machines
    MACHINES=(m1 m2)
    docker run -d --pull=never --name "$(ctr registry)" --network "$LIVE_NET" \
        --ip "${REGISTRY%:*}" registry:2.8.3 >>"$LOG"
    local machine docker_config
    wait_until 15 "fixture registry" mx m1 curl -fsS "http://$REGISTRY/v2/"
    docker save -o "$WORK/images.tar" "$CADDY_IMAGE" "$RESOLVER_IMAGE" busybox:stable
    for machine in "${MACHINES[@]}"; do
        docker_config=$(mx "$machine" cat /etc/docker/daemon.json |
            python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
        printf '%s\n' "$docker_config" | mx "$machine" sh -ec 'cat > /etc/docker/daemon.json'
        mx "$machine" systemctl restart docker
        wait_until 60 "inner Docker on $machine" inner_docker_up "$machine"
        mx "$machine" docker load <"$WORK/images.tar" >>"$LOG"
        if [[ $machine == m1 ]]; then
            mx m1 docker tag busybox:stable "$REGISTRY/live/busybox:stable"
            mx m1 docker push "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1
        fi
        mx "$machine" docker pull "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1
    done
    rm -f "$WORK/images.tar"
    touch "$WORK/images-ready"
}

verify_binary() {
    : "${NCA_SHA:?set NCA_SHA to the expected candidate SHA-256}"
    [[ $(sha256sum "$NCA_BIN" | cut -d' ' -f1) == "$NCA_SHA" ]]
}

enroll() {
    verify_binary
    test -f "$WORK/images-ready"
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
    [[ $(cut -d' ' -f1 <"$WORK/candidate.sha256") == "$NCA_SHA" ]]
    local machine token
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
    done
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    token=$(nca_on m1 machine invite --role worker | python3 "$HERE/lj.py" get value)
    printf '%s\n' "$token" |
        nca_on m2 join --peer "$(ip_of m1):7400" --token-stdin \
            --advertise "$(ip_of m2):7400" --reserve-cpu 0 >>"$LOG"
    wait_until 100 "two active machines" active
    printf 'Prepared %s on %s.\n' "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX.0/24"
}

active() {
    nca_on m1 machines | python3 -c '
import json, sys
machines = json.load(sys.stdin)["items"]
assert len(machines) == 2 and all(machine["state"] == "active" for machine in machines)
assert {machine["role"] for machine in machines} == {"worker", "controller"}
'
}

clean() {
    test -f "$WORK/fixture-owned"
    docker rm -f "$(ctr registry)" >/dev/null 2>&1 || true
    teardown
    rm -f "$KEY_FILE" "$WORK/nca" "$WORK/candidate.sha256" "$WORK/images.tar" \
        "$LOG" "$WORK/fixture-owned" "$WORK/images-ready"
    rmdir "$WORK"
}

case ${1:-} in
    prepare) verify_binary; bootstrap; enroll ;;
    bootstrap) bootstrap ;;
    enroll) enroll ;;
    measure)
        shift
        cd "$ROOT"
        export PYTHONPATH=$ROOT/sdk/python/src:$HELPER_DIR/.. PYTHONDONTWRITEBYTECODE=1
        python3 "$HELPER_DIR/contention.py" "$@"
        ;;
    clean) clean ;;
    *) printf 'Usage: %s prepare|bootstrap|enroll|measure [--verify-pause-readiness]|clean\n' "$0" >&2; exit 2 ;;
esac
