#!/usr/bin/env bash
# EDGE-302: the product run. Two clusters, one after the other: 3 machines for the live part, 4 for cases a, c, e, d,
# b+f and the 20 seeds. Each part waits (30 min at most) for a 1-minute load below 8, as its bounds in time ask.
#   run.sh OUT_DIR [live3|main|both]
#   run.sh OUT_DIR control-a|control-e        (with NCA_BIN set to the mutant)
# env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN, and check.py's E302_CASES, E302_SEEDS, E302_WATCH_S;
#      E302_KEEP=1 leaves the cluster up.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge302} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [live3|main|both|control-a|control-e]}")
WHAT=${2:-both}
FLEET=$REPO/docs/testing/1.2.2-backlog/helpers/shared/fleet.sh
export PYTHONPATH=$REPO/sdk/python/src
mkdir -p "$OUT"
rc=0

wait_load() {
    local i
    [ "${E302_NOWAIT:-0}" = 1 ] && return 0   # the uncounted shake-out only
    for i in $(seq 60); do
        awk '{exit !($1 < 8)}' /proc/loadavg && return 0
        sleep 30
    done
    echo "load still not below 8 after 30 minutes: $(uptime)"
}

part() {  # part NAME MACHINES PART_ARG
    local name=$1 n=$2 what=$3 dir=$OUT/$1
    mkdir -p "$dir"
    bash "$HERE/up.sh" "$n" "$dir/up.log" || { echo "$name up exit 2" | tee "$dir/exit.txt"; rc=2; FLEET_SIZE=$n bash "$FLEET" clean >/dev/null 2>&1; return; }
    wait_load
    { echo "start $(uptime)"; echo "C: free bytes $(df -B1 --output=avail /mnt/c | tail -1)"; python3 --version; docker version --format '{{.Server.Version}}'; } >"$dir/env.txt" 2>&1
    python3 "$HERE/check.py" "$what" "$dir" 2>&1 | tee "$dir/check.log"
    local code=${PIPESTATUS[0]}
    { echo "check exit $code"; echo "end $(uptime)"; } >>"$dir/env.txt"
    [ "$code" = 0 ] || rc=1
    for i in $(seq "$n"); do
        docker exec "$LIVE_PREFIX-m$i" journalctl -u nca --no-pager -o short-unix 2>/dev/null | grep -iE "drain|leave|refus|unmount|detach|WARN|ERROR" |
            gzip >"$dir/journal-m$i.txt.gz"
    done
    if [ "${E302_KEEP:-0}" != 1 ]; then
        FLEET_SIZE=$n bash "$FLEET" clean >/dev/null 2>&1
    fi
}

case $WHAT in
live3) part live3 3 live3 ;;
main) part main 4 main ;;
both)
    part live3 3 live3
    part main 4 main
    ;;
control-a) E302_CASES=a part control-a 4 main ;;
control-e) E302_CASES=e part control-e 4 main ;;
*) echo "unknown part $WHAT"; exit 2 ;;
esac
echo "run exit $rc"
exit $rc
