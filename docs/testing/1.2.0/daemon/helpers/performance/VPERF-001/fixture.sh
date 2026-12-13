#!/usr/bin/env bash
# Only operates on the disposable nca-v3batch fixture, using the local Docker image store.
set -euo pipefail
umask 077

HELPERS=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../shared" && pwd)
ROOT=$(cd "$HELPERS/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
LIVE_PREFIX=nca-v3batch
LIVE_SUBNET_PREFIX=172.31.237
LIVE_CPUS=4
LIVE_MEMORY=4g
LIVE_MACHINES=4
WORK=${VPERF_WORK:-/tmp/nca-v3batch-vperf}
LOG=$WORK/fixture.log
KEY_FILE=$WORK/api_key
LIVE_WORK=$WORK
VPERF_SHARED=$HELPERS

source <(sed 's/\r$//;s@^HELPERS=.*@HELPERS=\$VPERF_SHARED@' "$HELPERS/live.sh")
LIVE_IMAGE=nca-live-machine:1
LOCAL_IMAGES=(busybox:stable nginx:stable-alpine nginx:mainline-alpine python:3.11-slim-bookworm)
FIXTURE_IMAGES=(busybox:stable nginx:stable-alpine nginx:mainline-alpine python:3.11)

configure_inner_docker() {
    local machine=$1 key=$2 value=$3 config
    config=$(mx "$machine" cat /etc/docker/daemon.json |
        python3 -c 'import json,sys; conf=json.load(sys.stdin); conf[sys.argv[1]] = [sys.argv[2]]; print(json.dumps(conf))' "$key" "$value")
    printf '%s\n' "$config" | mx "$machine" sh -ec '
        next=/etc/docker/daemon.json.next
        cat >"$next"
        mv "$next" /etc/docker/daemon.json
    '
    mx "$machine" systemctl restart docker
    wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
}

prepare_offline() {
    local machine idx image ref
    test ! -e "$KEY_FILE"
    mkdir -p "$WORK"
    : >"$LOG"
    docker image inspect "$LIVE_IMAGE" registry:2.8.3 "${LOCAL_IMAGES[@]}" "${LIVE_IMAGES[@]}" >/dev/null
    docker network create --internal --subnet "$LIVE_SUBNET_PREFIX.0/24" \
        --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG"
    start_machines
    docker run --pull=never -d --name "$(ctr registry)" --network "$LIVE_NET" \
        --ip "${REGISTRY%:*}" registry:2.8.3 >>"$LOG"
    docker save -o "$WORK/images.tar" "${LOCAL_IMAGES[@]}" "${LIVE_IMAGES[@]}"
    for machine in "${MACHINES[@]}"; do
        configure_inner_docker "$machine" insecure-registries "$REGISTRY"
        mx "$machine" docker load <"$WORK/images.tar" >>"$LOG"
    done
    for idx in "${!LOCAL_IMAGES[@]}"; do
        image=${LOCAL_IMAGES[idx]}
        ref=$REGISTRY/live/${FIXTURE_IMAGES[idx]}
        mx m1 docker tag "$image" "$ref"
        mx m1 docker push "$ref" >>"$LOG" 2>&1
        for machine in "${MACHINES[@]}"; do
            mx "$machine" docker pull "$ref" >>"$LOG" 2>&1
        done
    done
    rm -f "$WORK/images.tar"
    for image in "${FIXTURE_IMAGES[@]}"; do
        ref=$REGISTRY/live/$image
        printf '%s %s\n' "$image" "$(mx m1 docker image inspect "$ref" --format '{{index .RepoDigests 0}}')"
    done >"$WORK/images.txt"
}

mirror_proxy_images() {
    local machine image
    local images=("library/$CADDY_IMAGE" "$RESOLVER_IMAGE")
    test ! -e "$KEY_FILE"
    test "$(docker network inspect --format '{{.Internal}}' "$LIVE_NET")" = true
    for machine in registry "${MACHINES[@]}"; do
        test "$(docker inspect --format '{{range $name, $_ := .NetworkSettings.Networks}}{{println $name}}{{end}}' "$(ctr "$machine")")" = "$LIVE_NET"
    done
    for image in "${images[@]}"; do
        mx m1 docker tag "docker.io/$image" "$REGISTRY/$image"
        mx m1 docker push "$REGISTRY/$image" >>"$LOG" 2>&1
    done
    for machine in "${MACHINES[@]}"; do
        configure_inner_docker "$machine" registry-mirrors "http://$REGISTRY"
    done
    printf 'Mirrored proxy images at http://%s on %s\n' "$REGISTRY" "$LIVE_NET"
}

# 1.1 uses status while 1.2 uses state in the machine list.
active() {
    nca_on m1 machines |
        python3 -c 'import json,sys; rows=json.load(sys.stdin)["items"]; sys.exit(len(rows) != 4 or any(m.get("state", m.get("status")) != "active" for m in rows))' &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}

reset() {
    local machine
    for machine in "${MACHINES[@]}"; do
        mx "$machine" nca uninstall --purge >>"$LOG"
        mx "$machine" sh -ec 'test ! -e /var/lib/nca; test ! -e /etc/nca; test -z "$(docker ps -aq)"'
    done
    rm -f "$KEY_FILE"
}

clean_fixture() {
    docker rm -fv "$(ctr registry)" >/dev/null 2>&1 || true
    clean
}

case ${1:-} in
    prepare) prepare_offline ;;
    mirror) mirror_proxy_images ;;
    enroll) enroll ;;
    reset) reset ;;
    clean) clean_fixture ;;
    *)
        printf 'Usage: %s prepare|mirror|enroll|reset|clean\n' "$0" >&2
        exit 2
        ;;
esac
