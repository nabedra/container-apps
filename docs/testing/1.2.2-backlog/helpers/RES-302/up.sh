#!/usr/bin/env bash
# RES-302: the cluster. m1, m2, m4 (controllers) and m3, m5 (workers), each 2 CPUs and 2 GiB, joined; m6 (1 CPU,
# 1 GiB) installed and idle: the check joins it. Every machine gets capacity_grace 10 s, capacity_repeat 200 s and
# the fake metadata service in /etc/nca/config.json. It sources the fixture's functions and replaces only the machine
# list and how a machine is started. The state (/var/lib/nca) is on the container's filesystem, not on a tmpfs: the
# check kills machine containers and starts them again.
#
#   LIVE_PREFIX=nca-bl-x LIVE_SUBNET_PREFIX=172.31.N LIVE_CLONE=tNN NCA_BIN=binary bash up.sh up LOG_FILE
#   ... bash up.sh clean
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res302} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4 m5 m6)

start_machines() {
    local m cpus mem mods=()
    docker network inspect "$LIVE_NET" >/dev/null 2>&1 ||
        docker network create --subnet "$LIVE_SUBNET_PREFIX.0/24" --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG" 2>&1 || return 1
    [ -d /lib/modules ] && mods=(-v /lib/modules:/lib/modules:ro)
    for m in "${MACHINES[@]}"; do
        case $m in
            m6) cpus=1 mem=1g ;;
            *) cpus=2 mem=2g ;;
        esac
        docker run -d --name "$(ctr "$m")" --hostname "$m" \
            --privileged --cgroupns=private --cpus "$cpus" --memory "$mem" \
            --network "$LIVE_NET" --ip "$(ip_of "$m")" \
            --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
            -v "$(ctr "$m")-docker:/var/lib/docker" "${mods[@]}" "$LIVE_IMAGE" >>"$LOG" 2>&1 || return 1
        wait_until 45 "systemd boot on $m" mx "$m" systemctl is-active --quiet multi-user.target || return 1
    done
}

case ${1:-} in
clean)
    clean
    docker volume rm "$LIVE_PREFIX-m5-docker" "$LIVE_PREFIX-m6-docker" >/dev/null 2>&1
    rm -rf "$LIVE_WORK"
    ;;
up)
    OUT="$(realpath -m "${2:?usage: up.sh up LOG_FILE}")"
    if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then echo "network $LIVE_NET exists" | tee "$OUT"; exit 2; fi
    {
        echo "uptime $(uptime)"
        echo "commit $(git rev-parse HEAD); binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    } >"$OUT"
    prepare >>"$OUT" 2>&1 || { tail -5 "$OUT"; exit 2; }
    docker cp "$SELF/imds.py" "$(ctr client):/signals/imds.py" >>"$OUT" 2>&1 || cp "$SELF/imds.py" "$WORK/signals/"
    docker exec -d "$(ctr client)" python3 /signals/imds.py 8081
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        printf '{"capacity_grace": {"secs": 10, "nanos": 0}, "capacity_repeat": {"secs": 200, "nanos": 0}, "metadata_url": "http://%s.30:8081"}\n' "$LIVE_SUBNET_PREFIX" |
            docker exec -i "$(ctr "$machine")" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat > /etc/nca/config.json; chmod 600 /etc/nca/config.json'
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG" || exit 2
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    [ -s "$KEY_FILE" ] || { echo "init failed" >>"$OUT"; exit 2; }
    join_machine m2 m1 controller --ingress || exit 2
    join_machine m3 m2 worker || exit 2
    join_machine m4 m2 controller || exit 2
    join_machine m5 m2 worker || exit 2
    five() {
        nca_on m1 machines |
            python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 5 or any(m["state"] != "active" for m in i))' &&
            nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
    }
    wait_until 150 "five active machines, three voters" five || { echo "not five active machines" >>"$OUT"; exit 2; }
    for machine in "${MACHINES[@]}"; do
        echo "$machine nca sha256 $(docker exec "$LIVE_PREFIX-$machine" sha256sum /usr/local/bin/nca | cut -c1-16) limits $(docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "$LIVE_PREFIX-$machine")" >>"$OUT"
    done
    echo "up done uptime $(uptime)" >>"$OUT"
    ;;
*)
    echo "usage: up.sh up LOG_FILE | clean" >&2
    exit 2
    ;;
esac
