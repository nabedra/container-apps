#!/usr/bin/env bash
# COR-304: the four machines of the record on the live fixture.
#   m1  no limit on the machine container (docker run --cpus 0 --memory 0), nca init
#   m2  docker --cpus 2 --memory 2g (swap 4g, as docker run gives; docker update, before it joins), controller with --ingress
#   m3  fixture default 2 CPUs and 3g, worker, nca join --reserve-cpu 0.5 --reserve-memory 1Gi --reserve-disk 5Gi
#   m4  fixture default 2 CPUs and 3g, controller, nca join --reserve-memory 1Gi only
# Usage: cluster.sh up LOG_FILE | clean      (LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN in the environment)
# The admin key goes to $LIVE_WORK/api_key (mode 600) and never to a log.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:?NCA_BIN}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail

cmd=${1:-}
case $cmd in
clean)
    clean
    rm -rf "$LIVE_WORK"
    ;;
up)
    OUTLOG="$(realpath -m "${2:?usage: cluster.sh up LOG_FILE}")"
    # Machine containers without any limit; limits are set per machine below.
    export LIVE_CPUS=0 LIVE_MEMORY=0
    {
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
    } >"$OUTLOG"
    prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    # The limits the record names, set before the machine joins (a join measures again).
    docker update --cpus 2 --memory 2g --memory-swap 4g "$(ctr m2)" >>"$OUTLOG" 2>&1 || exit 2
    docker update --cpus 2 --memory 3g --memory-swap 6g "$(ctr m3)" >>"$OUTLOG" 2>&1 || exit 2
    docker update --cpus 2 --memory 3g --memory-swap 6g "$(ctr m4)" >>"$OUTLOG" 2>&1 || exit 2
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    nca_on m1 cluster status >"$WORK/initial-cluster.json"
    join_machine m2 m1 controller --ingress
    join_machine m3 m2 worker --reserve-cpu 0.5 --reserve-memory 1Gi --reserve-disk 5Gi
    join_machine m4 m2 controller --reserve-memory 1Gi
    wait_until 120 "four active machines" active || exit 2
    for m in m1 m2 m3 m4; do
        echo "$m $(docker inspect -f 'cpus={{.HostConfig.NanoCpus}} memory={{.HostConfig.Memory}} swap={{.HostConfig.MemorySwap}}' "$(ctr "$m")")" >>"$OUTLOG"
    done
    echo "cluster up: m1 init, m2 controller+ingress, m3 worker, m4 controller; load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUTLOG"
    ;;
*)
    echo "usage: cluster.sh up LOG_FILE | clean" >&2
    exit 2
    ;;
esac
