#!/usr/bin/env bash
# EDGE-008: a second, separate cluster ("B") next to the live cluster of the same prefix, for the page tokens of another cluster.
# Two machine containers x1 (init) and x2 (worker) on the network of the live fixture, at <subnet>.51 and <subnet>.52, named
# <prefix>-x1 and <prefix>-x2, with volumes <prefix>-x1-docker and <prefix>-x2-docker. Its admin API key goes to
# $LIVE_WORK/b/api_key (mode 0600) and is never printed.
#
#   LIVE_PREFIX=nca-bl-edge008 LIVE_SUBNET_PREFIX=172.31.251 NCA_BIN=<binary> bash second.sh up
#   LIVE_PREFIX=... bash second.sh down        (removes exactly those two containers and two volumes)
set -uo pipefail
P=${LIVE_PREFIX:?}
SUB=${LIVE_SUBNET_PREFIX:?}
NET=$P-net
WORK=${LIVE_WORK:-$HOME/nca123/live-$P}
B=$WORK/b
LJ=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../.." && pwd)/scripts/live/lj.py
IMAGE=${LIVE_BASE_IMAGE:-nca-live-machine:1}

wait_until() { # SECONDS DESCRIPTION CMD...
    local secs=$1 desc=$2 deadline
    shift 2
    deadline=$((SECONDS + secs))
    until "$@" >/dev/null 2>&1; do
        [ "$SECONDS" -ge "$deadline" ] && { echo "deadline passed: $desc" >&2; return 1; }
        sleep 3
    done
}

case ${1:-} in
up)
    umask 077
    mkdir -p "$B"
    test -x "$NCA_BIN" || exit 2
    for n in 1 2; do
        docker run -d --name "$P-x$n" --hostname "x$n" --privileged --cgroupns=private --cpus 2 --memory 3g \
            --network "$NET" --ip "$SUB.5$n" --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
            -v "$P-x$n-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro "$IMAGE" >/dev/null || exit 2
    done
    for n in 1 2; do
        wait_until 60 "systemd on x$n" docker exec "$P-x$n" systemctl is-active --quiet multi-user.target || exit 2
        wait_until 180 "inner docker on x$n" docker exec "$P-x$n" docker version --format '{{.Server.Version}}' || exit 2
        # the fixture registry is plain HTTP: the daemon resolves images through the inner Docker, as on the live machines
        docker exec -i "$P-x$n" sh -ec 'cat > /etc/docker/daemon.json' <<JSON || exit 2
{"bip": "10.210.0.1/24", "storage-driver": "overlay2", "log-driver": "json-file", "log-opts": {"max-size": "10m", "max-file": "2"}, "insecure-registries": ["$SUB.29:5000"]}
JSON
        docker exec "$P-x$n" systemctl restart docker || exit 2
        wait_until 180 "inner docker on x$n after restart" docker exec "$P-x$n" docker version --format '{{.Server.Version}}' || exit 2
        docker cp "$NCA_BIN" "$P-x$n:/usr/local/bin/nca" || exit 2
        docker exec "$P-x$n" nca install >/dev/null || exit 2
        wait_until 60 "socket on x$n" docker exec "$P-x$n" test -S /run/nca/nca.sock || exit 2
    done
    # init: the answer holds the admin key; only the key goes to a 0600 file.
    docker exec "$P-x1" nca --json init --name "$P-b" --advertise "$SUB.51:7400" 2>/dev/null |
        python3 "$LJ" get api_key >"$B/api_key" || exit 2
    test -s "$B/api_key" || exit 2
    docker exec "$P-x1" nca --json machine invite --role worker 2>/dev/null | python3 "$LJ" get value >"$B/join" || exit 2
    docker exec -i "$P-x2" nca --json join --peer "$SUB.51:7400" --token-stdin --advertise "$SUB.52:7400" <"$B/join" >/dev/null 2>&1 || exit 2
    rm -f "$B/join"
    wait_until 120 "two machines of B active" bash -c "docker exec $P-x1 nca --json machines | python3 -c 'import json,sys; i=json.load(sys.stdin)[\"items\"]; sys.exit(len(i)!=2 or any(m[\"state\"]!=\"active\" for m in i))'" || exit 2
    echo "cluster B up: x1 $SUB.51 (controller), x2 $SUB.52 (worker)"
    ;;
down)
    docker rm -f "$P-x1" "$P-x2" >/dev/null 2>&1
    docker volume rm "$P-x1-docker" "$P-x2-docker" >/dev/null 2>&1
    rm -rf "$B"
    echo "cluster B removed"
    ;;
*)
    echo "usage: second.sh up|down" >&2
    exit 2
    ;;
esac
