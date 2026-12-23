#!/usr/bin/env bash
# CON-019: a cluster of N machines (m1..m3 controllers, the rest workers), after CON-018's cluster.sh.
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE.
#   bash cluster.sh up N OUT_DIR
#   bash cluster.sh down
set -u
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SHARED=$SELF/../shared
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}

case ${1:-} in
down)
    FLEET_SIZE=7 bash "$SHARED/fleet.sh" clean >/dev/null 2>&1
    ;;
up)
    N=$2
    OUT=$(realpath -m "$3")
    mkdir -p "$OUT"
    FLEET_SIZE=$N bash "$SHARED/fleet.sh" up "$OUT/fleet.log" || exit 2
    ROOT=$(cd "$SELF/../../../../.." && pwd)
    cd "$ROOT"
    # shellcheck disable=SC1091
    source "$ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
    set +eu +o pipefail

    umask 077
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE" || exit 2
    for ((i = 2; i <= N; i++)); do
        role=worker
        [ "$i" -le 3 ] && role=controller
        join_machine "m$i" m1 "$role" || exit 2
    done
    all_active() {
        nca_on m1 machines |
            python3 -c 'import json,sys; m=json.load(sys.stdin)["items"]; sys.exit(len(m) != int(sys.argv[1]) or any(x["state"] != "active" for x in m))' "$N" &&
            nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
    }
    wait_until 180 "$N active machines and 3 voters" all_active || exit 2
    {
        echo "cluster of $N: $(nca_on m1 machines | python3 -c 'import json,sys; print([(x["id"][-1], x["role"], x["state"]) for x in json.load(sys.stdin)["items"]])')"
        echo "leader $(nca_on m1 cluster status | python3 "$HERE/lj.py" get leader_id)"
        echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
    } | tee -a "$OUT/fleet.log"
    ;;
*)
    echo "usage: cluster.sh up N OUT_DIR | down" >&2
    exit 2
    ;;
esac
