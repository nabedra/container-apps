#!/usr/bin/env bash
# SEC-029. Usage: run.sh product|control|shake OUT_DIR
#   product: 7 controllers, seeds 0-19 (timed, under the shared lock), then the restart-and-retry of the revoked keys;
#            then a new cluster of 3 controllers, once per machine (timed, under the lock).
#   control: NCA_BIN=$HOME/nca123/rel/mut-SEC-029 ... 7 controllers, seed 0.
#   shake:   one seed and the live part, to shake the harness out (uncounted, no lock).
# Everything of the prefix is removed at the end unless KEEP=1.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec029} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-dffcb3e0}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
# the daemons' state in memory
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:mode=0700"
MODE=${1:?usage: run.sh product|control|shake OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control|shake OUT_DIR}")
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
LOCK=$HOME/nca123/locks/timed.lock
mkdir -p "$OUT" "$(dirname "$LOCK")"
cd "$SELF/../../../../.."
failed=0

clean() {
    docker rm -f -v "$LIVE_PREFIX-registry" >/dev/null 2>&1
    FLEET_SIZE=7 bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX-" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX-" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX-" | wc -l)"
}

up() {  # up N
    local free
    free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
    [ "$free" -ge 25 ] || { echo "disk C: ${free}G free"; exit 2; }
    clean
    FLEET_SIZE=$1 bash "$FLEET" up "$OUT/up-$1.log" || { tail -5 "$OUT/up-$1.log"; exit 2; }
    python3 -B "$SELF/check.py" enroll "$1" || exit 2
}

wait_load() {  # below 8, checked every 30 s for up to 30 minutes
    local waited=0
    while [ "$(awk '{print ($1 < 8) ? 0 : 1}' /proc/loadavg)" = 1 ] && [ $waited -lt 1800 ]; do
        sleep 30
        waited=$((waited + 30))
    done
    echo "waited ${waited}s for a load below 8: $(uptime)"
}
export -f wait_load

timed() {  # timed NAME CMD...: CMD under the shared lock, after the load wait
    local name=$1 asked
    shift
    asked=$(date +%s)
    if [ "$MODE" = shake ]; then
        "$@" 2>&1 | tee "$OUT/$name.log"
        return "${PIPESTATUS[0]}"
    fi
    flock "$LOCK" bash -c 'echo "lock: waited $(($(date +%s) - $1))s: $(uptime)"; shift; wait_load; "$@"; rc=$?; echo "lock released: $(uptime)"; exit $rc' \
        _ "$asked" "$@" 2>&1 | tee "$OUT/$name.log"
    return "${PIPESTATUS[0]}"
}

{
    echo "commit $(git rev-parse HEAD)"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "python $(python3 --version 2>&1); $(openssl version)"
    docker version --format 'host docker {{.Server.Version}}'
    uname -r
    echo "cpus $(nproc)"
    echo "uptime $(uptime)"
    echo "disk C: free $(df -BG --output=avail /mnt/c | tail -1)"
} >"$OUT/env.txt" 2>&1

SEEDS=0-19
[ "$MODE" = product ] || SEEDS=0
up 7
timed seeds python3 -B "$SELF/check.py" seeds "$OUT" "$SEEDS" || failed=1
if [ "$MODE" != control ]; then
    python3 -B "$SELF/check.py" revive "$OUT" 2>&1 | tee "$OUT/revive.log"
    [ "${PIPESTATUS[0]}" = 0 ] || failed=1
    up 3
    timed live python3 -B "$SELF/check.py" live "$OUT" || failed=1
fi
if [ -z "${KEEP:-}" ]; then
    clean
    rm -rf "$LIVE_WORK"
fi
echo "exit $failed; uptime $(uptime); disk C: free $(df -BG --output=avail /mnt/c | tail -1)"
exit $failed
