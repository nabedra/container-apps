#!/usr/bin/env bash
# CON-201 on five Docker machines of this host (three voters, then two standbys). Makes its cluster and removes it.
# Usage: bash run.sh OUT_DIR              the product run (all steps)
#        bash run.sh OUT_DIR control      the negative control on a cluster of its own
#        STEPS="up a grow b summary down" bash run.sh OUT_DIR     a part of the product run
#        CHUNK=1-7 STEPS=b bash run.sh OUT_DIR                    the seeds of part B in pieces
#        STEPS="up a grow ram b summary down" bash run.sh OUT_DIR  part B with the machines' state in RAM
# A smaller run (harness work only): SEEDS=99 ROUNDS=10 UNRELATED=2 LIVE_ROUNDS=3.
# Writes only below OUT_DIR; prints no key; exits non-zero when a required check fails.
set -uo pipefail
OUT=$(mkdir -p "${1:?usage: run.sh OUT_DIR [control]}" && cd "$1" && pwd)
MODE=${2:-product}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-con201} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-dffcb3e0} PYTHONDONTWRITEBYTECODE=1 FLEET_SIZE=5
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}

env_of() {
    date -u
    uptime
    echo "commit $(git -C "$HERE" rev-parse HEAD)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "sdk tree $(git -C "$HERE" rev-parse HEAD:sdk/python/src)"
    python3 --version
    docker --version
    uname -r
    echo "nproc $(nproc)"
    df -h /mnt/c | tail -1
}

step() { # step NAME command...: logs to OUT/NAME.log and records the exit and the load
    local name=$1
    shift
    echo "$name starts: $(uptime)" >>"$OUT/env.txt"
    "$@" 2>&1 | tee -a "$OUT/$name.log"
    local rc=${PIPESTATUS[0]}
    echo "$name exit $rc" | tee -a "$OUT/env.txt"
    echo "$name ends: $(uptime)" >>"$OUT/env.txt"
    return "$rc"
}

fleet_up() { nice -n 19 bash "$HERE/../shared/fleet.sh" up "$OUT/fleet-up.log" && python3 "$HERE/check.py" up; }
# /var/lib/nca of the five machines in RAM, the daemons restarted on the same state: part B writes several GB of Raft
# log per machine, and a host that is short of disk cannot take them. The precondition is checked at apply, in memory
# or on disk alike.
to_ram() {
    local m
    for m in 1 2 3 4 5; do docker exec "$LIVE_PREFIX-m$m" systemctl stop nca || return 1; done
    for m in 1 2 3 4 5; do
        docker exec "$LIVE_PREFIX-m$m" sh -ec 'rm -rf /tmp/nca-data; cp -a /var/lib/nca /tmp/nca-data
            rm -rf /var/lib/nca/* /var/lib/nca/.[!.]*
            mount -t tmpfs -o size=1500m,mode=700 tmpfs /var/lib/nca
            cp -a /tmp/nca-data/. /var/lib/nca/; rm -rf /tmp/nca-data' || return 1
    done
    for m in 1 2 3 4 5; do docker exec "$LIVE_PREFIX-m$m" systemctl start nca || return 1; done
    sleep 20
}
fleet_down() {
    bash "$HERE/../shared/fleet.sh" clean
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "^$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX")"
}

env_of >>"$OUT/env.txt" 2>&1
if [ "$MODE" = control ]; then
    step up fleet_up || { step down fleet_down; exit 2; }
    step control python3 "$HERE/check.py" control "$OUT"
    rc=$?
    step down fleet_down
    exit "$rc"
fi

rc_all=0
for s in ${STEPS:-up a grow b summary down}; do
    case $s in
    up) step up fleet_up || { step down fleet_down; exit 2; } ;;
    a) step a python3 "$HERE/check.py" a "$OUT" || rc_all=1 ;;
    ram) step ram to_ram || rc_all=1 ;;
    grow) step grow python3 "$HERE/check.py" grow || rc_all=1 ;;
    b) step b python3 "$HERE/check.py" b "$OUT" --seeds "${CHUNK:-${SEEDS:-1-20}}" || rc_all=1 ;;
    summary) step summary python3 "$HERE/check.py" summary "$OUT" || rc_all=1 ;;
    down) step down fleet_down ;;
    esac
done
exit "$rc_all"
