#!/usr/bin/env bash
# A disposable cluster for the update checks, built on docs/testing/1.2.0/daemon/helpers/shared/
# live.sh and scripts/live/lib.sh: N controllers (m1..mN) and M workers on Docker machines, the
# test CA in every machine's store before its daemon starts, a release source (source.sh) and
# `Updates(source=...)` deployed. Needs FIX_PREFIX and FIX_SUBNET (see common.sh).
#
#   cluster.sh up [--binary FILE] [--serve DIR] [--controllers 3] [--workers 2] [--ingress m2]
#                 [--manual] [--no-updates]
#   cluster.sh down                      remove every container, network, volume and tag of yours
#   cluster.sh endpoints                 name, machine id, role, raft role, ingress, endpoint
#   cluster.sh leader                    the leader's machine name, machine id and endpoint
#   cluster.sh ip NAME                   the address of a machine (NAME such as m1)
#   cluster.sh mx NAME CMD...            run in a machine (reads stdin: add </dev/null in a piped script)
#   cluster.sh cli NAME ARGS...          nca --json on a machine
#   cluster.sh py CMD ARGS...            one clients.py command in a throwaway container
#   cluster.sh load start LOAD [--netns NAME] CMD ARGS...   a client that runs until stopped
#   cluster.sh load stop [LOAD...]       stop clients (SIGTERM) and print their summaries
#   cluster.sh block-source NAME         nft rule on that machine that drops packets to the source
#   cluster.sh unblock-source NAME
#
# Outputs of clients are in $FIX_WORK/out; the admin key is $FIX_WORK/api_key (0600, never print it).
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/shared/final/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

CONTROLLERS=3
WORKERS=2
if [ -f "$WORK/config" ]; then
    # shellcheck disable=SC1091
    source "$WORK/config"
fi

# live.sh and lib.sh, for this cluster's names, with as many machines as asked.
load_live() {
    export LIVE_PREFIX=$FIX_PREFIX LIVE_SUBNET_PREFIX=$FIX_SUBNET LIVE_WORK=$WORK CLIENT_IMAGE=$PY_IMAGE
    # shellcheck source=docs/testing/1.2.0/daemon/helpers/shared/live.sh
    source "$ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
    MACHINES=()
    local i
    for i in $(seq $((CONTROLLERS + WORKERS))); do MACHINES+=("m$i"); done
    ip_of() { echo "$LIVE_SUBNET_PREFIX.$((10 + ${1#m}))"; }
}

endpoint_of() { echo "https://$(ip_of "$1"):7400"; }

# run_py [docker run words...] -- clients.py words: a container with the SDK and the helpers.
run_py() {
    local extra=()
    while [ "$1" != -- ]; do extra+=("$1"); shift; done
    shift
    docker run --user "$(id -u):$(id -g)" --label "nca.fixture=$FIX_PREFIX" \
        -v "$ROOT/sdk/python:/sdk:ro" -v "$SHARED:/fix:ro" -v "$WORK/out:/out" -v "$KEY_FILE:/key:ro" \
        -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 -e "NCA_ENDPOINT=$(endpoint_of m1)" \
        -e "NCA_FIXTURE_IMAGE=$REGISTRY/live/busybox:stable" "${extra[@]}" "$PY_IMAGE" python -u /fix/clients.py "$@"
}
py() { run_py --rm --network "$NET" -- "$@"; }

all_active() {
    local want=$((CONTROLLERS + WORKERS))
    nca_on m1 machines |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != int(sys.argv[1]) or any(m["state"] != "active" for m in items))' "$want" &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx "$CONTROLLERS"
}

stage() { printf 'up %4ss %s\n' "$((SECONDS - START))" "$*"; }

up() {
    local binary=$UPD/A serve=$UPD/release-A ingress=m2 manual=() updates=1
    while [ $# -gt 0 ]; do
        case $1 in
        --binary) binary=$(realpath "$2"); shift 2 ;;
        --serve) serve=$(realpath "$2"); shift 2 ;;
        --controllers) CONTROLLERS=$2; shift 2 ;;
        --workers) WORKERS=$2; shift 2 ;;
        --ingress) ingress=$2; shift 2 ;;
        --manual) manual=(--manual); shift ;;
        --no-updates) updates=0; shift ;;
        *) die "unknown option $1" ;;
        esac
    done
    [ -x "$binary" ] || die "no binary at $binary"
    docker ps -a --format '{{.Names}}' | grep -q "^$FIX_PREFIX-" && die "$FIX_PREFIX-* exists: cluster.sh down first"
    # The subnet must be free: a network of another run there makes `network create` fail.
    local other
    other=$(docker network ls -q | xargs docker network inspect \
        -f '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}' | grep -F " $FIX_SUBNET.0/24" | grep -v "^$NET " || true)
    [ -z "$other" ] || die "subnet $FIX_SUBNET.0/24 is taken by: $other"
    quiet_wait
    START=$SECONDS
    umask 077
    # A fresh cluster starts clean: the source's settings, its access log and the client outputs
    # of an earlier cluster of this prefix are set aside.
    if [ -d "$WORK/src" ] || [ -d "$WORK/out" ]; then
        local prev
        prev=$WORK/prev-$(date -u +%Y%m%dT%H%M%S.%NZ)
        mkdir -p "$prev"
        [ ! -d "$WORK/src" ] || mv "$WORK/src" "$prev/src"
        [ ! -d "$WORK/out" ] || mv "$WORK/out" "$prev/out"
    fi
    mkdir -p "$WORK/out"
    printf 'CONTROLLERS=%s\nWORKERS=%s\n' "$CONTROLLERS" "$WORKERS" >"$WORK/config"
    load_live
    stage "machines, client, registry and images ($FIX_PREFIX on $FIX_SUBNET.0/24)"
    prepare >/dev/null
    stage "release source"
    bash "$SHARED/source.sh" start
    bash "$SHARED/source.sh" publish "$serve"
    stage "CA and binary on ${#MACHINES[@]} machines"
    install -m 755 "$binary" "$WORK/nca"
    sha256sum "$WORK/nca" | tee "$WORK/candidate.sha256"
    local m
    for m in "${MACHINES[@]}"; do
        # A journal that outlives a stop of the machine (/run is a tmpfs there).
        mx "$m" sh -c 'mkdir -p /var/log/journal && journalctl --flush'
        bash "$SHARED/source.sh" trust "$(ctr "$m")"
        docker cp "$WORK/nca" "$(ctr "$m"):/usr/local/bin/nca"
    done
    # 1.2.5: `nca setup` and `nca join` install the daemon themselves (no `nca install`).
    stage "nca setup and nca join"
    MX_TIMEOUT=240 nca_on m1 setup --name "$FIX_PREFIX" --advertise "$(ip_of m1):7400" </dev/null |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    chmod 600 "$KEY_FILE"
    local i role flags
    for i in $(seq 2 $((CONTROLLERS + WORKERS))); do
        role=worker
        [ "$i" -gt "$CONTROLLERS" ] || role=controller
        flags=()
        [ "m$i" != "$ingress" ] || flags=(--ingress)
        MX_TIMEOUT=240 join_machine "m$i" m1 "$role" "${flags[@]}"
    done
    wait_until 180 "all machines active, $CONTROLLERS voters" all_active || die "the cluster did not form (see $LOG)"
    if [ "$updates" = 1 ]; then
        stage "Updates(source=$(bash "$SHARED/source.sh" url))"
        py declare --source "$(bash "$SHARED/source.sh" url)" "${manual[@]}"
    fi
    endpoints | tee "$WORK/machines.tsv"
    py status
    stage "ready"
}

endpoints() {
    load_live
    nca_on m1 machines | python3 -c '
import json, sys
subnet = sys.argv[1]
for m in sorted(json.load(sys.stdin)["items"], key=lambda m: m["id"]):
    ip = m["address"].rsplit(":", 1)[0]
    name = "m%d" % (int(ip.rsplit(".", 1)[1]) - 10)
    print(name, m["id"], m["role"], m.get("raft_role") or "-", "ingress" if m.get("ingress") else "-",
          "https://%s:7400" % ip, sep="\t")
' "$FIX_SUBNET"
}

leader() {
    endpoints | awk -F'\t' '$4 == "leader" { print $1 "\t" $2 "\t" $6 }'
}

load() {
    local action=$1
    shift
    case $action in
    start)
        local name=$1 network=(--network "$NET")
        shift
        if [ "$1" = --netns ]; then
            network=(--network "container:$FIX_PREFIX-$2")
            shift 2
        fi
        quiet_wait
        load_live
        docker rm -f "$FIX_PREFIX-load-$name" >/dev/null 2>&1 || true
        rm -f "$WORK/out/$name.jsonl" "$WORK/out/$name.jsonl.summary.json"
        run_py -d --name "$FIX_PREFIX-load-$name" "${network[@]}" -- "$@" --out "/out/$name.jsonl" >/dev/null
        ;;
    stop)
        local names=("$@") n
        if [ ${#names[@]} = 0 ]; then
            mapfile -t names < <(docker ps -a --format '{{.Names}}' | sed -n "s/^$FIX_PREFIX-load-//p")
        fi
        # All signals first, so the clients stop at the same time.
        for n in "${names[@]}"; do docker kill -s TERM "$FIX_PREFIX-load-$n" >/dev/null 2>&1 || true; done
        for n in "${names[@]}"; do
            timeout 120 docker wait "$FIX_PREFIX-load-$n" >/dev/null 2>&1 || true
            printf '== %s\n' "$n"
            if [ -f "$WORK/out/$n.jsonl.summary.json" ]; then
                cat "$WORK/out/$n.jsonl.summary.json"
            else
                docker logs --tail 30 "$FIX_PREFIX-load-$n" 2>&1
            fi
            docker rm -f "$FIX_PREFIX-load-$n" >/dev/null 2>&1 || true
        done
        ;;
    *) die "load start|stop" ;;
    esac
}

down() {
    load_live
    # -v: the registry image declares a volume of its own.
    docker ps -aq --filter "name=^$FIX_PREFIX-" | xargs -r docker rm -f -v >/dev/null
    clean >/dev/null 2>&1 || true
    docker volume ls -q | grep "^$FIX_PREFIX-" | xargs -r docker volume rm >/dev/null || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$KEY_FILE" "$PKI" "$WORK/nca" "$WORK/images.tar"
    local left
    left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } |
        grep "^$FIX_PREFIX-" || true)
    [ -z "$left" ] || die "left behind: $left"
    printf 'removed every %s-* object; outputs stay in %s\n' "$FIX_PREFIX" "$WORK"
}

block_source() {
    load_live
    mx "$1" nft -f - <<EOF
table inet fix_block_source {
    chain out { type filter hook output priority -10; ip daddr $FIX_SUBNET.40 drop; }
}
EOF
}

command=${1:-}
[ $# -eq 0 ] || shift
case $command in
up) up "$@" </dev/null ;;
down) down </dev/null ;;
endpoints) endpoints </dev/null ;;
leader) leader </dev/null ;;
ip) load_live; ip_of "$1" ;;
mx) load_live; mx "$@" ;;
cli) load_live; nca_on "$@" </dev/null ;;
py) load_live; py "$@" ;;
load) load "$@" ;;
block-source) block_source "$1" ;;
unblock-source) load_live; mx "$1" nft delete table inet fix_block_source </dev/null ;;
*) sed -n '2,23p' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
esac
