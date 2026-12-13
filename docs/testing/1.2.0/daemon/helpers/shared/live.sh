#!/usr/bin/env bash
# Four disposable Debian machines for v3 integration checks. Run from Linux/WSL.
set -euo pipefail

HELPERS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HELPERS/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
LIVE_PREFIX=${LIVE_PREFIX:-nca-v3check}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238}
LIVE_MACHINES=4
NCA_BIN=${NCA_BIN:-$HOME/.cache/nca120-cargo/debug/nca}
WORK=${LIVE_WORK:-${TMPDIR:-/tmp}/$LIVE_PREFIX}
LOG=$WORK/fixture.log
KEY_FILE=$WORK/api_key
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000

# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGE=${LIVE_BASE_IMAGE:-nca-live-machine:1}
LIVE_IMAGES=("$CADDY_IMAGE" "$RESOLVER_IMAGE")

join_machine() {
    local machine=$1 peer=$2 role=$3 token
    shift 3
    token=$(nca_on "$peer" machine invite --role "$role" |
        python3 "$HERE/lj.py" get value)
    printf '%s\n' "$token" |
        nca_on "$machine" join --peer "$(ip_of "$peer"):7400" \
            --token-stdin --advertise "$(ip_of "$machine"):7400" "$@" >>"$LOG"
}

prepare() {
    local machine port repository docker_config
    umask 077
    mkdir -p "$WORK"
    : >"$LOG"
    docker image inspect "$LIVE_IMAGE" "$CLIENT_IMAGE" registry:2.8.3 \
        busybox:stable "${LIVE_IMAGES[@]}" >/dev/null
    start_machines
    start_client
    docker run -d --name "$(ctr registry)" --network "$LIVE_NET" \
        --ip "${REGISTRY%:*}" -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
    port=$(docker port "$(ctr registry)" 5000/tcp)
    repository=$port/live/busybox:stable
    printf '%s\n' "$repository" >"$WORK/registry-push-ref"
    wait_until 30 "registry $port" curl -fsS "http://$port/v2/"
    docker tag busybox:stable "$repository"
    docker push "$repository" >>"$LOG" 2>&1
    docker save -o "$WORK/images.tar" "${LIVE_IMAGES[@]}"
    for machine in "${MACHINES[@]}"; do
        docker_config=$(mx "$machine" cat /etc/docker/daemon.json |
            python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
        printf '%s\n' "$docker_config" | mx "$machine" sh -ec 'cat > /etc/docker/daemon.json'
        mx "$machine" systemctl restart docker
        wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
        mx "$machine" docker load <"$WORK/images.tar" >>"$LOG"
        mx "$machine" docker pull "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1
    done
    rm -f "$WORK/images.tar"
    printf 'Prepared %s at %s; log %s\n' "$LIVE_PREFIX" "$REGISTRY" "$LOG"
}

enroll() {
    local machine
    test -x "$NCA_BIN"
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    "$WORK/nca" --version
    sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
    done
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    nca_on m1 cluster status >"$WORK/initial-cluster.json"
    python3 "$HERE/lj.py" len voter_ids <"$WORK/initial-cluster.json" | grep -qx 1
    join_machine m2 m1 controller --ingress
    join_machine m3 m2 worker
    join_machine m4 m2 controller
    wait_until 120 "four active machines" active
    for machine in m1 m2 m4; do
        nca_on "$machine" cluster status >"$WORK/$machine-cluster.json"
    done
    printf 'Enrolled %s, controllers m1/m2/m4 and worker m3\n' "$LIVE_PREFIX"
}

replace_binary() {
    local machine leader
    test -x "$NCA_BIN"
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca.next"
    "$WORK/nca.next" --version
    leader=$(nca_on m1 cluster status | python3 "$HERE/lj.py" get leader_id)
    for machine in m1 m2 m4 m3; do
        if [ "$(printf '%016d' "${machine#m}")" != "$leader" ]; then
            restart_with_binary "$machine"
        fi
    done
    case $leader in
        0000000000000001) restart_with_binary m1 ;;
        0000000000000002) restart_with_binary m2 ;;
        0000000000000004) restart_with_binary m4 ;;
        *) printf 'Unexpected leader machine ID %s\n' "$leader" >&2; return 1 ;;
    esac
    mv "$WORK/nca.next" "$WORK/nca"
    sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
    printf 'Updated %s from %s\n' "$LIVE_PREFIX" "$NCA_BIN"
    cat "$WORK/candidate.sha256"
}

restart_with_binary() {
    local machine=$1
    docker cp "$WORK/nca.next" "$(ctr "$machine"):/usr/local/bin/nca.next"
    mx "$machine" mv -f /usr/local/bin/nca.next /usr/local/bin/nca
    mx "$machine" systemctl restart nca
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
    wait_until 90 "four active machines after replacing $machine" active
    printf 'Replaced candidate on %s\n' "$machine"
}

active() {
    nca_on m1 machines |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != 4 or any(m["state"] != "active" for m in items))' &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}

client() {
    local endpoint=$1
    shift
    NCA_API_KEY=$(cat "$KEY_FILE") timeout "${CX_TIMEOUT:-600}" docker exec -i \
        -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of "$endpoint"):7400" \
        -e NCA_API_KEY -e "NCA_FIXTURE_IMAGE=$REGISTRY/live/busybox:stable" "$(ctr client)" "$@"
}

clean() {
    if [ -f "$WORK/registry-push-ref" ]; then
        docker image rm "$(cat "$WORK/registry-push-ref")" >/dev/null 2>&1 || true
    fi
    docker rm -f "$(ctr registry)" >/dev/null 2>&1 || true
    teardown
    rm -f "$KEY_FILE"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    case ${1:-} in
        prepare) prepare ;;
        enroll) enroll ;;
        replace-binary) replace_binary ;;
        client) shift; client "$@" ;;
        cli) shift; nca_on "$@" ;;
        clean) clean ;;
        *) printf 'Usage: %s prepare|enroll|replace-binary|client MACHINE CMD...|cli MACHINE ARGS...|clean\n' "$0" >&2; exit 2 ;;
    esac
fi
