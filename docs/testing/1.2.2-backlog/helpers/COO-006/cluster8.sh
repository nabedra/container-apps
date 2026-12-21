#!/usr/bin/env bash
# COO-006: eight machines of the live fixture (m1 init, m2 and m3 controllers = the 3 voters, m4 and m5
# controllers = the 2 standbys, m6, m7 and m8 workers), enrolled by the steps below. Uses the functions of the
# shared fixture (docs/testing/1.2.0/daemon/helpers/shared/live.sh) with MACHINES widened to eight and `ip_of`
# widened to m8 (the fixture's own list ends at m7).
# Usage: cluster8.sh prepare|install|enroll|status|clean
# Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE (as bin/live), NCA_BIN (default rel/CURRENT).
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:?} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
CLONE=${LIVE_CLONE:?}
# shellcheck disable=SC1090
source ~/nca123/$CLONE/docs/testing/1.2.0/daemon/helpers/shared/live.sh
MACHINES=(m1 m2 m3 m4 m5 m6 m7 m8)
ip_of() { printf '%s.1%s' "$LIVE_SUBNET_PREFIX" "${1#m}"; }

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

# One join at a time, each waited for, so that m4 and m5 arrive after the three voters exist.
enroll() {
    umask 077
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    local n=1 step m peer role
    for step in "m2 m1 controller" "m3 m1 controller" "m4 m1 controller" "m5 m1 controller" \
        "m6 m1 worker" "m7 m1 worker" "m8 m1 worker"; do
        read -r m peer role <<<"$step"
        join_machine "$m" "$peer" "$role"
        n=$((n + 1))
        wait_until 180 "$n machines active" machines_active "$n"
    done
}

machines_active() {
    nca_on m1 machines |
        python3 -c 'import json,sys; n=int(sys.argv[1]); items=json.load(sys.stdin)["items"]; sys.exit(len(items) != n or any(m["state"] != "active" for m in items))' "$1"
}

case ${1:-} in
    prepare) prepare ;;
    install) install_all ;;
    enroll) enroll ;;
    status) nca_on m1 cluster status; nca_on m1 machines ;;
    clean) clean ;;
    *) echo "usage: cluster8.sh prepare|install|enroll|status|clean" >&2; exit 2 ;;
esac
