#!/usr/bin/env bash
# CON-018: a cluster of N machines (CON-013's) (m1..m3 controllers, the rest workers) with proxy.py on every
# machine's Docker socket. Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE.
#   bash cluster.sh up N OUT_DIR
#   bash cluster.sh down OUT_DIR
set -u
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SHARED=$SELF/../shared
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}

stop_proxy() {
    local out=$1
    [ -f "$out/proxy.pid" ] && sudo kill "$(cat "$out/proxy.pid")" 2>/dev/null
    rm -f "$out/proxy.pid"
}

case ${1:-} in
down)
    stop_proxy "$2"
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
    MACHINES=()
    for ((i = 1; i <= N; i++)); do MACHINES+=("m$i"); done

    port=$(docker port "$(ctr registry)" 5000/tcp | head -n 1)
    rm -f "$OUT/attempts.jsonl" "$OUT/images.json"
    : >"$OUT/attempts.jsonl"
    sudo sh -c "nohup python3 -I '$SELF/proxy.py' '$OUT' '$LIVE_PREFIX' '$(IFS=,; echo "${MACHINES[*]}")' '$port' >'$OUT/proxy.log' 2>&1 & echo \$! >'$OUT/proxy.pid'"
    wait_until 30 "proxy" grep -q '^proxy up' "$OUT/proxy.log" || { cat "$OUT/proxy.log"; exit 2; }

    for m in "${MACHINES[@]}"; do
        mx "$m" cat /etc/nca/config.json |
            python3 -c 'import json,sys; c=json.load(sys.stdin); c["docker_socket"]="/run/nca-c018.sock"; print(json.dumps(c, indent=2))' >"$OUT/config-$m.json" || exit 2
        mx "$m" sh -ec 'cat > /etc/nca/config.json' <"$OUT/config-$m.json" || exit 2
        rm -f "$OUT/config-$m.json"
        mx "$m" systemctl restart nca || exit 2
        wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock || exit 2
    done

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
    echo "usage: cluster.sh up N OUT_DIR | down OUT_DIR" >&2
    exit 2
    ;;
esac
