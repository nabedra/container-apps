#!/usr/bin/env bash
# SEC-029. Usage: run.sh MODE OUT_DIR [SEEDS]
#   seeds    a cluster of SEC029_SIZE controllers (default 7), the given seeds (default 0-19), then the
#            restart-and-retry of the revoked keys
#   live     a new cluster of 3 controllers, once per machine, with the CLI
#   control  the mutant that caches token lookups for 60 s, seed 0. On a runner the mutant is built here from the
#            checked-out product; on the laptop give NCA_BIN (built with ~/nca123/bin/mutant).
#   relay    supplement, not part of the record: 7 controllers, 2 of them relaying members, the given seeds, with
#            SEC029_RATE writes a second to each, to see the streams and reads through a relaying member
#   shake    one seed, the restart of every daemon and one live round, to shake the harness out (uncounted)
# On the laptop (where /mnt/c exists) the timed parts run under the shared lock and everything of the prefix is
# removed at the end; a runner is thrown away, and its machines stay up for the workflow to read their journals.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec029} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.111} LIVE_CLONE=${LIVE_CLONE:-t2}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export SEC029_SIZE=${SEC029_SIZE:-7}
# the daemons' state in memory
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:mode=0700"
usage='usage: run.sh seeds|live|control|relay|shake OUT_DIR [SEEDS]'
MODE=${1:?$usage}
OUT=$(realpath -m "${2:?$usage}")
SEEDS=${3:-0-19}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../.." && pwd)
FLEET="$SELF/../shared/fleet.sh"
LOCK=$HOME/nca123/locks/timed.lock
mkdir -p "$OUT" "$(dirname "$LOCK")"
cd "$ROOT"
failed=0
if [ -d /mnt/c ]; then RUNNER=; LOAD_WAIT=1800; else RUNNER=1; LOAD_WAIT=240; KEEP=${KEEP:-1}; fi
export LOAD_WAIT

if [ "$MODE" = control ] && [ -z "${NCA_BIN:-}" ]; then
    [ -n "$RUNNER" ] || { echo "on the laptop build the mutant with ~/nca123/bin/mutant and give NCA_BIN"; exit 2; }
    git apply --verbose "$SELF/cache-token-lookups-60s.patch" || exit 2
    git diff --stat -- daemon
    (cd daemon && cargo build --release --locked 2>&1 | tail -3; exit "${PIPESTATUS[0]}") || exit 2
    mkdir -p "$HOME/nca123/rel"
    cp daemon/target/release/nca "$HOME/nca123/rel/mut-SEC-029"
    git checkout -q -- daemon
    export NCA_BIN=$HOME/nca123/rel/mut-SEC-029
fi
export NCA_BIN=${NCA_BIN:-$(cat "$HOME/nca123/rel/CURRENT")}

clean() {
    docker rm -f -v "$LIVE_PREFIX-registry" >/dev/null 2>&1
    FLEET_SIZE=7 bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX-" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX-" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX-" | wc -l)"
}

up() {  # up N
    if [ -z "$RUNNER" ]; then
        local free
        free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
        [ "$free" -ge 25 ] || { echo "disk C: ${free}G free"; exit 2; }
    fi
    clean
    local asked=$(date +%s)
    FLEET_SIZE=$1 bash "$FLEET" up "$OUT/up-$1.log" || { tail -5 "$OUT/up-$1.log"; exit 2; }
    python3 -B "$SELF/check.py" enroll "$1" || exit 2
    echo "cluster of $1 up and enrolled in $(($(date +%s) - asked))s: $(uptime)"
    if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q "wg could not configure"; then
        echo "runner without WireGuard" | tee "$OUT/wg.txt"
        exit 97
    fi
}

wait_load() {  # below 8, checked every 10 s for up to $LOAD_WAIT seconds
    local waited=0
    while [ "$(awk '{print ($1 < 8) ? 0 : 1}' /proc/loadavg)" = 1 ] && [ $waited -lt "$LOAD_WAIT" ]; do
        sleep 10
        waited=$((waited + 10))
    done
    echo "waited ${waited}s for a load below 8: $(uptime)"
}
export -f wait_load

timed() {  # timed NAME CMD...: CMD under the shared lock, after the load wait
    local name=$1 asked
    shift
    asked=$(date +%s)
    flock "$LOCK" bash -c 'echo "lock: waited $(($(date +%s) - $1))s: $(uptime)"; shift; wait_load; "$@"; rc=$?; echo "lock released: $(uptime)"; exit $rc' \
        _ "$asked" "$@" 2>&1 | tee "$OUT/$name.log"
    return "${PIPESTATUS[0]}"
}

{
    echo "commit $(git rev-parse HEAD)"
    echo "mode $MODE, seeds $SEEDS, size $SEC029_SIZE"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    echo "python $(python3 --version 2>&1); $(openssl version)"
    docker version --format 'host docker {{.Server.Version}}'
    uname -r
    echo "cpus $(nproc)"
    free -g | head -2
    echo "uptime $(uptime)"
    [ -n "$RUNNER" ] || echo "disk C: free $(df -BG --output=avail /mnt/c | tail -1)"
} 2>&1 | tee "$OUT/env.txt"

seeds() {  # seeds RANGE
    up "$SEC029_SIZE"
    timed seeds python3 -B "$SELF/check.py" seeds "$OUT" "$1" || failed=1
    python3 -B "$SELF/check.py" revive "$OUT" 2>&1 | tee "$OUT/revive.log"
    [ "${PIPESTATUS[0]}" = 0 ] || failed=1
    local i
    for i in $(seq "$SEC029_SIZE"); do  # the daemons' own words, without openraft's flood of one warning
        docker exec "$LIVE_PREFIX-m$i" journalctl -u nca --no-pager | grep -v ProgressResponder | tail -n 150 | cut -c1-400 | gzip >"$OUT/journal-m$i.log.gz"
    done
}

live() {  # live ROUNDS
    up 3
    timed live python3 -B "$SELF/check.py" live "$OUT" "$1" || failed=1
}

case $MODE in
seeds) seeds "$SEEDS" ;;
live) live 3 ;;
control)
    up "$SEC029_SIZE"
    timed seeds python3 -B "$SELF/check.py" seeds "$OUT" 0 || failed=1
    ;;
relay)
    export SEC029_SIZE=7 SEC029_RATE=${SEC029_RATE:-5}
    up 7
    timed relay python3 -B "$SELF/check.py" seeds "$OUT" "$SEEDS" || failed=1
    ;;
shake)
    seeds 0
    live 1
    ;;
*) echo "$usage"; exit 2 ;;
esac
if [ -z "${KEEP:-}" ]; then
    clean
    rm -rf "$LIVE_WORK"
fi
echo "exit $failed; uptime $(uptime)"
exit $failed
