#!/usr/bin/env bash
# COR-011: one fresh fleet of three uninitialised machines per seed, on a network that stays up, beside one registry and one client.
#
#   LIVE_PREFIX=nca-bl-cor011 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3 NCA_BIN=binary \
#       bash fleet3.sh base LOG        network, registry (busybox pushed), client container (SDK of the clone at /sdk)
#       bash fleet3.sh machines LOG    three machine containers m1..m3 with `nca install` run on each (not initialised)
#       bash fleet3.sh drop            remove the machines and their volumes only (network, registry, client stay)
#       bash fleet3.sh clean           remove everything of this prefix
#
# It sources the fixture's own functions (docs/testing/1.2.0/daemon/helpers/shared/live.sh) and overrides the machine list.
# With INSECURE_REG=1 each machine's inner Docker also trusts the fixture registry (the way `live prepare` sets it up).
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:?NCA_BIN} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3)

cmd=${1:-}
case $cmd in
base)
    OUTLOG="$(realpath -m "${2:?usage: fleet3.sh base LOG}")"
    umask 077
    mkdir -p "$WORK"
    : >"$LOG"
    docker image inspect "$LIVE_IMAGE" "$CLIENT_IMAGE" registry:2.8.3 busybox:stable >/dev/null || exit 2
    docker network inspect "$LIVE_NET" >/dev/null 2>&1 ||
        docker network create --subnet "$LIVE_SUBNET_PREFIX.0/24" --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG" 2>&1 || exit 2
    start_client || exit 2
    docker run -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "${REGISTRY%:*}" -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG" || exit 2
    port=$(docker port "$(ctr registry)" 5000/tcp)
    repository=$port/live/busybox:stable
    printf '%s\n' "$repository" >"$WORK/registry-push-ref"
    wait_until 30 "registry $port" curl -fsS "http://$port/v2/" || exit 2
    docker tag busybox:stable "$repository"
    docker push "$repository" >>"$LOG" 2>&1 || exit 2
    echo "base up: network $LIVE_NET, registry $REGISTRY, client $(ctr client); load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUTLOG"
    ;;
machines)
    OUTLOG="$(realpath -m "${2:?usage: fleet3.sh machines LOG}")"
    umask 077
    start_machines || { tail -5 "$LOG" >>"$OUTLOG"; exit 2; }
    for machine in "${MACHINES[@]}"; do
        wait_until 180 "inner docker on $machine" inner_docker_up "$machine" || exit 2
        if [ "${INSECURE_REG:-0}" = 1 ]; then
            conf=$(mx "$machine" cat /etc/docker/daemon.json |
                python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$REGISTRY")
            printf '%s\n' "$conf" | mx "$machine" sh -ec 'cat > /etc/docker/daemon.json'
            mx "$machine" systemctl restart docker
            wait_until 90 "inner docker restarted on $machine" inner_docker_up "$machine" || exit 2
        fi
        docker cp "$NCA_BIN" "$(ctr "$machine"):/usr/local/bin/nca" >>"$LOG" 2>&1 || exit 2
        mx "$machine" nca install >>"$LOG" 2>&1 || exit 2
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    echo "machines up: ${MACHINES[*]} installed, not initialised; load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUTLOG"
    ;;
drop)
    for m in "${MACHINES[@]}"; do
        docker rm -f "$(ctr "$m")" >/dev/null 2>&1
        docker volume rm "$(ctr "$m")-docker" >/dev/null 2>&1
    done
    ;;
clean)
    clean
    rm -rf "$LIVE_WORK"
    ;;
*)
    echo "usage: fleet3.sh base LOG | machines LOG | drop | clean" >&2
    exit 2
    ;;
esac
