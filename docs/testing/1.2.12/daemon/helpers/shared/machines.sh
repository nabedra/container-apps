#!/usr/bin/env bash
# The Docker machines of one check. harness.py runs it. By hand, from Linux or WSL:
#
#   machines.sh up NAME BINARY [MACHINES [VOTERS]]   3 or 4 machines in one cluster, m1 and m2 are ingress, or 1
#   machines.sh down NAME                            removes what `up NAME` made and nothing else
#   machines.sh guard NAME PID                       waits until PID is gone, then `down NAME`
#
# NAME is made of letters and digits, as vstep001. Everything is called nca-NAME-... and has a network of its own,
# so checks with other names run beside it. Two registries belong to it: .29:5000 is open, .28:5000 wants the
# login in WORK/login. The first VOTERS machines (3) are controllers, the others workers.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
action=${1:-} name=${2:-}
[[ $action =~ ^(up|down|guard)$ && $name =~ ^[a-z0-9]+$ ]] || { sed -n '2,11s/^# \{0,1\}//p' "$0" >&2; exit 2; }

export LIVE_PREFIX=nca-$name LIVE_WORK=${TMPDIR:-/tmp}/nca-$name-work LIVE_CPUS=${LIVE_CPUS:-4} LIVE_MEMORY=${LIVE_MEMORY:-4g}
net=nca-$name-net

down() {
    docker ps -aq --filter "name=^/nca-$name-" | xargs -r docker rm -f -v >/dev/null 2>&1 || true
    docker volume ls -q | { grep "^nca-$name-" || true; } | xargs -r docker volume rm >/dev/null 2>&1 || true
    docker network rm "$net" >/dev/null 2>&1 || true
    rm -rf "$LIVE_WORK"
}

guard() { # PID
    while kill -0 "$1" 2>/dev/null; do sleep 1; done
    exec 9>"$LIVE_WORK.lock"
    flock -n 9 || return 0 # the next check of this name has it, and began with `down`
    down
}

# A network of 172.30.0.0/16 that nothing uses. The name decides where the search begins.
network() {
    local n i first
    first=$(printf %s "$name" | cksum | cut -d' ' -f1)
    for i in $(seq 0 249); do
        n=$(((first + i) % 250))
        # An address without a route of its own goes to the default gateway.
        ip -4 route get "172.30.$n.1" 2>/dev/null | grep -q ' via ' || continue
        if docker network create --subnet "172.30.$n.0/24" --gateway "172.30.$n.1" "$net" >/dev/null 2>&1; then
            export LIVE_SUBNET_PREFIX=172.30.$n
            return
        fi
    done
    echo "No free network in 172.30.0.0/16: docker network ls shows what holds them" >&2
    return 1
}

# The machine of scripts/live, whose Docker may also pull from the registries of these checks.
machine_image() {
    local base=nca-live-machine:1
    docker image inspect "$base" >/dev/null 2>&1 ||
        docker build -q -t "$base" -f "$root/scripts/live/Dockerfile.machine" "$root/scripts/live" >/dev/null
    docker build -q -t nca-check-machine:1 - >/dev/null <<EOF
FROM $base
RUN sed -i '1s|{|{ "insecure-registries": ["172.30.0.0/16"],|' /etc/docker/daemon.json
EOF
}

registries() {
    local password
    password=$(openssl rand -hex 12)
    (umask 077; printf 'check %s\n' "$password" >"$LIVE_WORK/login")
    mkdir "$LIVE_WORK/auth"
    # The python image has bcrypt in its C library, which is what the registry reads.
    printf %s "$password" | docker run -i --rm --name "nca-$name-hash" python:3.11-slim-bookworm python3 -W ignore -c \
        'import crypt,sys; print("check:" + crypt.crypt(sys.stdin.read(), crypt.mksalt(crypt.METHOD_BLOWFISH)))' \
        >"$LIVE_WORK/auth/htpasswd"
    docker run -d --name "nca-$name-registry" --network "$net" --ip "$LIVE_SUBNET_PREFIX.29" \
        -p 127.0.0.1::5000 registry:2.8.3 >/dev/null
    docker run -d --name "nca-$name-private" --network "$net" --ip "$LIVE_SUBNET_PREFIX.28" \
        -p 127.0.0.1::5000 -v "$LIVE_WORK/auth:/auth:ro" -e REGISTRY_AUTH=htpasswd \
        -e REGISTRY_AUTH_HTPASSWD_REALM=check -e REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd registry:2.8.3 >/dev/null
}

formed() { # MACHINES VOTERS
    nca_on m1 machines </dev/null | python3 -c 'import json, sys
machines = json.load(sys.stdin)["items"]
sys.exit(len(machines) != int(sys.argv[1]) or any(m["state"] != "active" for m in machines)
         or sum(bool(m["ingress"]) for m in machines) != min(2, len(machines)))' "$1" &&
        nca_on m1 cluster status </dev/null |
        python3 -c 'import json, sys; sys.exit(len(json.load(sys.stdin)["voter_ids"]) != int(sys.argv[1]))' "$2"
}

up() { # BINARY MACHINES VOTERS
    local binary m role pids=() pid failed= started=$SECONDS
    binary=$(realpath "$1")
    down
    (umask 077; mkdir "$LIVE_WORK")
    network
    # shellcheck source=/dev/null
    source "$here/../../../../1.2.0/daemon/helpers/shared/live.sh"
    root=$ROOT
    MACHINES=(m1 m2 m3 m4)
    MACHINES=("${MACHINES[@]:0:$2}")
    : >"$LOG"
    machine_image
    LIVE_IMAGE=nca-check-machine:1
    registries &
    pids+=($!)
    for m in "${MACHINES[@]}"; do
        (
            MACHINES=("$m")
            start_machines
            wait_until 90 "Docker on $m" inner_docker_up "$m"
            docker cp -q "$binary" "$(ctr "$m"):/usr/local/bin/nca"
        ) &
        pids+=($!)
    done
    # All of them, so that nothing is still being made when a failure takes the rest down.
    for pid in "${pids[@]}"; do wait "$pid" || failed=1; done
    [ -z "$failed" ] || { tail -5 "$LOG" >&2; return 1; }
    MX_TIMEOUT=240 mx m1 nca setup </dev/null >"$LIVE_WORK/setup" 2>&1 ||
        { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<key>/g' "$LIVE_WORK/setup" >&2; return 1; }
    (umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$LIVE_WORK/setup" | head -1 >"$KEY_FILE")
    rm "$LIVE_WORK/setup"
    for m in "${MACHINES[@]:1}"; do
        role=controller
        [ "${m#m}" -le "$3" ] || role=worker
        if [ "$m" = m2 ]; then set -- "$1" "$2" "$3" --ingress; else set -- "$1" "$2" "$3"; fi
        MX_TIMEOUT=240 join_machine "$m" m1 "$role" "${@:4}" </dev/null || { tail -5 "$LOG" >&2; return 1; }
    done
    wait_until 180 "$2 active machines, the first two of them ingress, $3 controllers" formed "$2" "$3" ||
        { echo "The cluster did not form:" >&2; tail -20 "$LOG" >&2; return 1; }
    echo "$LIVE_SUBNET_PREFIX" >"$LIVE_WORK/subnet"
    echo "nca-$name: $2 machines in $LIVE_SUBNET_PREFIX.0/24 after $((SECONDS - started)) s"
}

case $action in
up)
    binary=${3:?the nca binary to run} machines=${4:-3} voters=${5:-3}
    [[ $machines =~ ^[134]$ && $voters =~ ^[13]$ && $voters -le $machines ]] ||
        { echo "1, 3 or 4 machines, 1 or 3 voters" >&2; exit 2; }
    trap 'code=$?; [ $code = 0 ] || down; exit $code' EXIT
    trap 'exit 130' INT TERM HUP
    up "$binary" "$machines" "$voters"
    ;;
down) down ;;
guard) guard "$3" ;;
esac
