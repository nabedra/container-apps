#!/usr/bin/env bash
# EDGE-020: the cluster. m1, m2, m3 (controllers, 2 CPUs, 2 GiB, 2 GiB of disk) and m4 (16 CPUs, 16 GiB, 16 GiB of
# disk), installed and idle: the check joins it. /var/lib/nca of every machine is a tmpfs, whose size is the disk the
# daemon measures. It sources the fixture's functions and replaces only the machine list and how a machine is started.
#
#   LIVE_PREFIX=nca-bl-x LIVE_SUBNET_PREFIX=172.31.N NCA_BIN=binary bash up.sh up LOG_FILE
#   ... bash up.sh clean
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge020} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4)

start_machines() {
    local m cpus mem disk mods=()
    docker network inspect "$LIVE_NET" >/dev/null 2>&1 ||
        docker network create --subnet "$LIVE_SUBNET_PREFIX.0/24" --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG" 2>&1 || return 1
    [ -d /lib/modules ] && mods=(-v /lib/modules:/lib/modules:ro)
    for m in "${MACHINES[@]}"; do
        case $m in
            m4) cpus=16 mem=16g disk=16g ;;
            *) cpus=2 mem=2g disk=2g ;;
        esac
        docker run -d --name "$(ctr "$m")" --hostname "$m" \
            --privileged --cgroupns=private --cpus "$cpus" --memory "$mem" \
            --network "$LIVE_NET" --ip "$(ip_of "$m")" \
            --tmpfs /run --tmpfs /run/lock --tmpfs /tmp --tmpfs "/var/lib/nca:size=$disk,mode=0700" \
            -v "$(ctr "$m")-docker:/var/lib/docker" "${mods[@]}" "$LIVE_IMAGE" >>"$LOG" 2>&1 || return 1
        wait_until 45 "systemd boot on $m" mx "$m" systemctl is-active --quiet multi-user.target || return 1
    done
}

case ${1:-} in
clean)
    clean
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
    # The pod image: one layer of its own, so that the joining machine does not hold it beforehand.
    port=$(docker port "$(ctr registry)" 5000/tcp)
    printf 'FROM busybox:stable\nRUN echo edge020 > /edge020-layer\n' | docker build -q -t "$port/live/edge020:v1" - >>"$LOG" 2>&1 || exit 2
    docker push "$port/live/edge020:v1" >>"$LOG" 2>&1 || exit 2
    docker image rm "$port/live/edge020:v1" >/dev/null 2>&1
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG" || exit 2
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    PYTHONPATH="$SELF/../shared" python3 -B - "$OUT" <<'PY'
import os, sys, time
import restore_lib as R
def say(t):
    line = time.strftime("%H:%M:%S ", time.gmtime()) + t
    open(sys.argv[1], "a").write(line + "\n"); print(line, flush=True)
key = R.init_cluster("m1", os.environ["LIVE_PREFIX"], "main")
say("init m1 ok")
for m in ("m2", "m3"):
    rc, body, took = R.join(m, "m1", "controller")
    say(f"join {m} controller rc={rc} {took:.1f}s")
    if rc:
        sys.exit(2)
api = R.Api(R.ip("m1"), key)
ok = R.wait_until("3 machines active", lambda: R.machines_active(api, 3) and len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 150)
say(f"3 active machines, 3 voters: {bool(ok)}")
sys.exit(0 if ok else 2)
PY
    rc=$?
    for m in "${MACHINES[@]}"; do
        echo "$m nca sha256 $(docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | cut -c1-16) $(docker exec "$LIVE_PREFIX-$m" nca --version) limits $(docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "$LIVE_PREFIX-$m")" >>"$OUT"
    done
    echo "up done rc=$rc uptime $(uptime)" >>"$OUT"
    exit $rc
    ;;
*)
    echo "usage: up.sh up LOG_FILE | clean" >&2
    exit 2
    ;;
esac
