#!/usr/bin/env bash
# COR-016. One cluster of 3 controllers, made fresh by up.sh and removed at the end. Each part waits (30 min at most)
# for a 1-minute load below 8, as the record's bound in time asks.
#   run.sh OUT_DIR             the product run: the live case, then the 50 seeds
#   run.sh OUT_DIR seeds       the seeds only (COR016_SEEDS picks them)
#   run.sh OUT_DIR control     the live case only (with NCA_BIN set to the mutant)
# env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN COR016_SEEDS; COR016_NOWAIT=1 (uncounted shake-out only),
#      COR016_KEEP=1 leaves the cluster up.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor016} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|seeds|control]}")
WHAT=${2:-product}
FLEET=$REPO/docs/testing/1.2.2-backlog/helpers/shared/fleet.sh
export PYTHONPATH=$REPO/sdk/python/src PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT"
rc=0

wait_load() {
    local i
    [ "${COR016_NOWAIT:-0}" = 1 ] && return 0
    for i in $(seq 60); do
        awk '{exit !($1 < 8)}' /proc/loadavg && return 0
        sleep 30
    done
    echo "load still not below 8 after 30 minutes: $(uptime)"
}

part() {  # part NAME
    local name=$1 dir=$OUT/$1
    mkdir -p "$dir"
    wait_load
    { echo "start $(uptime)"; echo "C: free bytes $(df -B1 --output=avail /mnt/c | tail -1)"; python3 --version; echo "docker $(docker version --format '{{.Server.Version}}')"; } >"$dir/env.txt" 2>&1
    python3 "$HERE/check.py" "$name" "$dir" 2>&1 | tee "$dir/check.log"
    local code=${PIPESTATUS[0]}
    { echo "check exit $code"; echo "end $(uptime)"; } >>"$dir/env.txt"
    [ "$code" = 0 ] || rc=1
}

bash "$HERE/up.sh" "$OUT/up.log" || { echo "up exit 2" | tee "$OUT/exit.txt"; bash "$FLEET" clean >/dev/null 2>&1; exit 2; }
case $WHAT in
product) part live; part seeds ;;
seeds) part seeds ;;
control) part control ;;
*) echo "unknown part $WHAT"; rc=2 ;;
esac
for i in 1 2 3; do
    docker exec "$LIVE_PREFIX-m$i" journalctl -u nca --no-pager -o short-unix 2>/dev/null | grep -iE "drain|refus|WARN|ERROR" |
        gzip >"$OUT/journal-m$i.txt.gz"
done
if [ "${COR016_KEEP:-0}" != 1 ]; then
    FLEET_SIZE=3 bash "$FLEET" clean >/dev/null 2>&1
fi
echo "run exit $rc"
exit $rc
