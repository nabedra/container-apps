#!/usr/bin/env bash
set -euo pipefail

export LIVE_PREFIX=nca-v3upgrade LIVE_SUBNET_PREFIX=172.31.236
export LIVE_WORK=/tmp/nca-v3upgrade
HELPERS=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../shared" && pwd)
# Normalize the shared scripts for Windows checkouts.
ROOT=$(cd "$HELPERS/../../../../../.." && pwd)
WORK=$LIVE_WORK
LOG=$WORK/fixture.log
HERE=$ROOT/scripts/live
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=("$CADDY_IMAGE" "$RESOLVER_IMAGE")
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000

prepare_offline() {
    local machine docker_config
    umask 077
    mkdir -p "$WORK"
    : >"$LOG"
    docker image inspect "$LIVE_IMAGE" "$CLIENT_IMAGE" registry:2.8.3 \
        busybox:stable "${LIVE_IMAGES[@]}" >/dev/null
    docker network create --internal --subnet "$LIVE_SUBNET_PREFIX.0/24" \
        --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG"
    start_machines
    start_client
    docker run --pull=never -d --name "$(ctr registry)" --network "$LIVE_NET" \
        --ip "${REGISTRY%:*}" registry:2.8.3 >>"$LOG"
    docker save -o "$WORK/images.tar" busybox:stable "${LIVE_IMAGES[@]}"
    for machine in "${MACHINES[@]}"; do
        docker_config=$(mx "$machine" cat /etc/docker/daemon.json |
            python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
        printf '%s\n' "$docker_config" | mx "$machine" sh -ec 'cat > /etc/docker/daemon.json'
        mx "$machine" systemctl restart docker
        wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
        mx "$machine" docker load <"$WORK/images.tar" >>"$LOG"
    done
    mx m1 docker tag busybox:stable "$REGISTRY/live/busybox:stable"
    mx m1 docker push "$REGISTRY/live/busybox:stable" >>"$LOG"
    for machine in "${MACHINES[@]}"; do
        mx "$machine" docker pull "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1
    done
    rm -f "$WORK/images.tar"
}

shared() {
    bash <(sed 's/\r$//;s@^HELPERS=.*@HELPERS=\$VMIG_HELPERS@;s@m\["state"\]@m.get("state", m.get("status"))@' \
        "$HELPERS/live.sh") "$@"
}

legacy_client() {
    local old_source=${OLD_SOURCE:-/tmp/nca-v3upgrade-build}
    docker cp "$old_source/sdk/python/src/nabedra_container_apps" "$(ctr client):/tmp/"
    docker cp "$HELPERS/../recovery/VMIG-001/populate.py" "$(ctr client):/tmp/populate.py"
    NCA_API_KEY=$(cat "$WORK/api_key") docker exec -i \
        -e PYTHONPATH=/tmp -e "NCA_ENDPOINT=https://$(ip_of m1):7400" \
        -e NCA_API_KEY -e "NCA_FIXTURE_IMAGE=$REGISTRY/live/busybox:stable" \
        "$(ctr client)" python3 /tmp/populate.py "$@"
}

offline_copy() {
    local copy=$WORK/$1 machine pid
    local pids=()
    mkdir -m 700 "$copy"
    for machine in "${MACHINES[@]}"; do
        mx "$machine" systemctl stop nca &
        pids+=("$!")
    done
    for pid in "${pids[@]}"; do wait "$pid"; done
    for machine in "${MACHINES[@]}"; do
        mx "$machine" bash -ec '
            if systemctl is-active --quiet nca; then exit 1; fi
            docker ps --format "{{.Names}}" | xargs -r docker stop >/dev/null
            test -z "$(docker ps -q)"
            cd /var/lib/nca
            for db in *.db; do
                if test -s "$db-wal"; then
                    test "$(sqlite3 "$db" "PRAGMA wal_checkpoint(TRUNCATE)")" = "0|0|0"
                fi
            done
        '
        sudo -n docker cp -a "$(ctr "$machine"):/var/lib/nca" "$copy/$machine"
        mx "$machine" journalctl -u nca -n 40 --no-pager >"$copy/$machine.shutdown.log"
    done
    printf 'Fenced four daemons and all inner containers. Offline copies in %s\n' "$copy"
}

start_fenced() {
    local machine
    for machine in m1 m2 m4; do
        mx "$machine" systemctl start nca
    done
    mx m3 systemctl start nca
    wait_until 90 "restarted three-voter quorum" quorum_ready
}

quorum_ready() {
    nca_on m1 cluster status | python3 -c '
import json, sys
status = json.load(sys.stdin)
sys.exit(not status["quorum_available"] or len(status["voter_ids"]) != 3)
'
}

local_ready() {
    nca_on m1 app pods local | python3 -c '
import json, sys
pods = json.load(sys.stdin)["items"]
sys.exit(len(pods) != 1 or not pods[0]["ready"])
'
}

activate() {
    local output=$WORK/$1 candidate=$2 displaced=${3:-v2} machine id
    for machine in "${MACHINES[@]}"; do
        mx "$machine" bash -ec '
            if systemctl is-active --quiet nca; then exit 1; fi
            test -z "$(docker ps -q)"
            test ! -e "$1"
        ' -- "/var/lib/nca.$displaced"
    done
    for machine in "${MACHINES[@]}"; do
        printf -v id '%016d' "${machine#m}"
        mx "$machine" mv /var/lib/nca "/var/lib/nca.$displaced"
        sudo -n docker cp -a "$output/$id" "$(ctr "$machine"):/var/lib/nca"
        docker cp "$candidate" "$(ctr "$machine"):/usr/local/bin/nca.next"
        mx "$machine" mv /usr/local/bin/nca.next /usr/local/bin/nca
    done
    printf 'Original writers and all original containers fenced before v3 startup\n'
    start_fenced
}

verify_live() {
    local machine pod owner='' limit expected_owner
    expected_owner=$(python3 -c 'import json,sys; print("m" + str(int(json.load(open(sys.argv[1]))["local_disks"][0]["machine"], 16)))' "$1")
    wait_until 90 "readiness of the migrated local app" local_ready
    for machine in "${MACHINES[@]}"; do
        mx "$machine" systemctl is-active --quiet nca
        for pod in $(mx "$machine" docker ps --filter label=nca.alloc=local/main/0 -q); do
            test -z "$owner"
            owner=$machine
            limit=$(mx "$machine" docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "$pod")
            test "$limit" = "40000000 25165824"
            mx "$machine" docker exec "$pod" sh -ec '
                test "$FIXTURE_SECRET" = fixture-secret-two
                sha256sum /data/sentinel
                nslookup -type=A local.internal
            '
        done
    done
    test "$owner" = "$expected_owner"
    printf 'One local volume writer on %s, expected secret version and Docker limits verified\n' "$owner"
    nca_on m1 app pods local | python3 -c '
import json, sys
pod, = json.load(sys.stdin)["items"]
assert (pod["max_cpu"], pod["max_memory"], pod["reserved_cpu"], pod["reserved_memory"]) == (0.04, 25165824, 0.02, 16777216), pod
print(json.dumps(pod))
'
}

export VMIG_HELPERS=$HELPERS
case ${1:-} in
    prepare) prepare_offline ;;
    enroll) shared enroll ;;
    cli) shift; nca_on "$@" ;;
    populate) shift; legacy_client "$@" ;;
    snapshot) offline_copy "${2:?copy label}" ;;
    start) start_fenced ;;
    activate) activate "${2:?staged copy label}" "${3:?candidate binary}" "${4:-v2}" ;;
    verify-live) verify_live "${2:?conversion report}" ;;
    client) shift; shared client "$@" ;;
    clean) shared clean ;;
    *) printf 'Usage: %s prepare|enroll|cli MACHINE ARGS...|populate PHASE|snapshot LABEL|start|activate LABEL BINARY|verify-live REPORT|client MACHINE CMD...|clean\n' "$0" >&2; exit 2 ;;
esac
