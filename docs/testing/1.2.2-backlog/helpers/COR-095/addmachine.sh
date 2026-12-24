#!/usr/bin/env bash
# COR-095: a fifth machine, larger than every machine of the fixture, that joins the live cluster later as a worker.
#   addmachine.sh create   start m5 (8 CPUs, 6 GB; the fixture's machines have 2 CPUs and 3 GB), prepare its inner Docker
#                          and install the binary of the cluster; it does not join
#   addmachine.sh join     m5 joins through m2 as a worker (capacity is added by this call)
#   addmachine.sh remove   remove the container m5 and its volume (the cluster's own `live clean` does not know m5)
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE as for ~/nca123/bin/live, and the cluster of `live prepare && live enroll`.
set -uo pipefail
cmd=${1:?create|join|remove}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export LIVE_CPUS=${M5_CPUS:-8} LIVE_MEMORY=${M5_MEMORY:-6g}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
# shellcheck disable=SC1090
source "$HOME/nca123/$LIVE_CLONE/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m5)
case $cmd in
create)
    start_machines || { echo "start of m5 failed" >&2; exit 2; }
    wait_until 90 "inner Docker on m5" inner_docker_up m5 || exit 2
    docker_config=$(mx m5 cat /etc/docker/daemon.json |
        python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
    printf '%s\n' "$docker_config" | mx m5 sh -ec 'cat > /etc/docker/daemon.json'
    mx m5 systemctl restart docker
    wait_until 90 "inner Docker on m5 after restart" inner_docker_up m5 || exit 2
    mx m5 docker pull "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1 || exit 2
    docker cp "$WORK/nca" "$(ctr m5):/usr/local/bin/nca"
    mx m5 nca install >>"$LOG" || exit 2
    wait_until 60 "NCA socket on m5" mx m5 test -S /run/nca/nca.sock || exit 2
    echo "m5 ready, not joined"
    ;;
join)
    join_machine m5 m2 worker || { echo "join of m5 failed" >&2; exit 2; }
    echo "m5 join command done"
    ;;
remove)
    docker rm -f "$(ctr m5)" >/dev/null 2>&1
    docker volume rm "$(ctr m5)-docker" "$(ctr m5)-data" >/dev/null 2>&1
    echo "m5 removed"
    ;;
*)
    echo "usage: addmachine.sh create|join|remove" >&2
    exit 2
    ;;
esac
