#!/usr/bin/env bash
# COR-125 live half: five machines (m1 init, m2/m4/m5 controllers, m3 worker), enrolled one step at a time so
# check.py can read the cluster status after each join. Uses the functions of the shared live fixture
# (docs/testing/1.2.0/daemon/helpers/shared/live.sh) with MACHINES widened to five.
# Usage: live5.sh prepare|install|init|join M PEER ROLE [FLAGS...]|clean
# Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE (as bin/live), NCA_BIN (default rel/CURRENT).
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:?} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
CLONE=${LIVE_CLONE:?}
# shellcheck disable=SC1090
source ~/nca123/$CLONE/docs/testing/1.2.0/daemon/helpers/shared/live.sh
MACHINES=(m1 m2 m3 m4 m5)

install_all() {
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
}

init_cluster() {
    umask 077
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
}

case ${1:-} in
    prepare) prepare ;;
    install) install_all ;;
    init) init_cluster ;;
    join) shift; join_machine "$@" ;;
    clean) clean ;;
    *) echo "usage: live5.sh prepare|install|init|join M PEER ROLE [FLAGS]|clean" >&2; exit 2 ;;
esac
