#!/usr/bin/env bash
# A fleet of FLEET_SIZE idle machines like shared/fleet.sh makes, but without a registry, a client container or the
# fixture images in each inner Docker (cluster B only needs daemons that gossip). Same machine image, same binary.
#
#   LIVE_PREFIX=nca-bl-x LIVE_SUBNET_PREFIX=172.31.N LIVE_CLONE=tNN NCA_BIN=binary FLEET_SIZE=3 \
#       bash fleet_light.sh up LOG_FILE | clean
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
FLEET_SIZE=${FLEET_SIZE:-3}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=()
for ((i = 1; i <= FLEET_SIZE; i++)); do MACHINES+=("m$i"); done
case ${1:-} in
up)
    LOG="$(realpath -m "${2:?usage: fleet_light.sh up LOG_FILE}")"
    umask 077
    mkdir -p "$WORK"
    echo "binary $NCA_BIN machines ${MACHINES[*]} load $(cut -d' ' -f1-3 /proc/loadavg)" >"$LOG"
    start_machines >>"$LOG" 2>&1 || { tail -5 "$LOG"; exit 2; }
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    echo "fleet up: ${MACHINES[*]} idle; load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$LOG"
    ;;
clean)
    LOG=/dev/null
    teardown
    rm -rf "$LIVE_WORK"
    ;;
*) echo "usage: fleet_light.sh up LOG_FILE | clean" >&2; exit 2 ;;
esac
