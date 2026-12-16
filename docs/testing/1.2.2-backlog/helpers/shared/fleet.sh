#!/usr/bin/env bash
# A fleet of N uninitialised machines (m1..mN, N up to 7) of the live fixture, with a registry and a client container.
# Nothing is enrolled: the check decides who inits, joins or restores (see restore_lib.py). Every machine runs the
# `nca` binary installed and idle (`nca install`), the way a fresh machine looks.
#
#   LIVE_PREFIX=nca-bl-x LIVE_SUBNET_PREFIX=172.31.N LIVE_CLONE=tNN NCA_BIN=binary FLEET_SIZE=5 \
#       bash fleet.sh up LOG_FILE            machines, registry, client, binary installed on each
#   ... bash fleet.sh push-image NAME:TAG    push a one-layer image FROM busybox:stable to the fixture registry as
#                                            <subnet>.29:5000/live/NAME:TAG (no machine holds its layer yet)
#   ... bash fleet.sh clean                  remove machines, registry, client, network, volumes of this prefix
#
# `live clean` of the fixture knows 4 machines only; this one knows FLEET_SIZE. It sources the fixture's own
# functions (docs/testing/1.2.0/daemon/helpers/shared/live.sh) and overrides only the machine list.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
FLEET_SIZE=${FLEET_SIZE:-5}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=()
for ((i = 1; i <= FLEET_SIZE; i++)); do MACHINES+=("m$i"); done

cmd=${1:-}
case $cmd in
clean)
    clean
    rm -rf "$LIVE_WORK"
    ;;
push-image)
    ref=${2:?usage: fleet.sh push-image NAME:TAG}
    port=$(docker port "$(ctr registry)" 5000/tcp)
    local_ref=$port/live/$ref
    printf 'FROM busybox:stable\nRUN echo "%s" > /fleet-layer\n' "$ref" | docker build -q -t "$local_ref" - >>"$LOG" 2>&1 || exit 2
    docker push "$local_ref" >>"$LOG" 2>&1 || exit 2
    docker image rm "$local_ref" >/dev/null 2>&1
    echo "$REGISTRY/live/$ref"
    ;;
up)
    OUTLOG="$(realpath -m "${2:?usage: fleet.sh up LOG_FILE}")"
    {
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
        echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
    } >"$OUTLOG"
    prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
    test -x "$NCA_BIN" || exit 2
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    echo "fleet up: ${MACHINES[*]} idle; load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUTLOG"
    ;;
*)
    echo "usage: fleet.sh up LOG_FILE | push-image NAME:TAG | clean" >&2
    exit 2
    ;;
esac
