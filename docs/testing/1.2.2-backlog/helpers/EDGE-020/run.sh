#!/usr/bin/env bash
# EDGE-020. One cluster made by up.sh, removed at the end.
#   run.sh OUT_DIR            the product run: the live part, then (under the shared lock, at a quiet load) the 50
#                             seeds and the disk case
#   run.sh OUT_DIR shake      uncounted: the live part, seed 0 and the disk case, no lock, no wait
#   run.sh OUT_DIR control    the same three, for the mutant (NCA_BIN)
# env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN EDGE020_SEEDS
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge020} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t8}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|shake|control]}")
MODE=${2:-product}
export PYTHONPATH=$REPO/sdk/python/src PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT"
rc=0

part() {  # part NAME
    local dir=$OUT/$1
    mkdir -p "$dir"
    { echo "start $(date -u +%FT%TZ) $(uptime)"; echo "C: free bytes $(df -B1 --output=avail /mnt/c | tail -1)"; } >"$dir/env.txt"
    python3 -B "$HERE/check.py" "$1" "$dir" 2>&1 | tee "$dir/check.log"
    local code=${PIPESTATUS[0]}
    { echo "$1 exit $code"; echo "end $(date -u +%FT%TZ) $(uptime)"; } >>"$dir/env.txt"
    [ "$code" = 0 ] || rc=1
}

timed() {  # the parts with a bound in time, run under the shared lock
    local i
    echo "lock held after $(($(date +%s) - ASKED)) s at $(date -u +%FT%TZ); $(uptime)" | tee "$OUT/lock.txt"
    for i in $(seq 60); do
        awk '{exit !($1 < 8)}' /proc/loadavg && break
        sleep 30
    done
    echo "counted part starts after $(($(date +%s) - ASKED)) s at $(date -u +%FT%TZ); $(uptime)" | tee -a "$OUT/lock.txt"
    part seeds
    part disk
    echo "counted part ends at $(date -u +%FT%TZ); $(uptime)" | tee -a "$OUT/lock.txt"
    return $rc
}

{
    echo "mode $MODE; $(date -u +%FT%TZ)"
    echo "check commit $(git -C "$HERE" rev-parse HEAD); uncommitted files under helpers/EDGE-020: $(git -C "$HERE" status --porcelain -- "$HERE" | wc -l)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    echo "host $(nproc) cpus, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, kernel $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "start $(uptime)"
} >"$OUT/env.txt"
bash "$HERE/up.sh" up "$OUT/up.log" || { echo "up exit 2" | tee "$OUT/exit.txt"; bash "$HERE/up.sh" clean >/dev/null 2>&1; exit 2; }
part live
case $MODE in
product)
    mkdir -p ~/nca123/locks
    export OUT HERE rc ASKED
    ASKED=$(date +%s)
    export -f part timed
    flock ~/nca123/locks/timed.lock bash -c 'set -uo pipefail; timed' || rc=1
    ;;
shake | control)
    export EDGE020_SEEDS=${EDGE020_SEEDS:-0}
    part seeds
    part disk
    ;;
*) echo "unknown mode $MODE"; rc=2 ;;
esac
for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-unix 2>/dev/null | grep -E "WARN|ERROR" |
        gzip >"$OUT/journal-$m.txt.gz"
done
bash "$HERE/up.sh" clean >/dev/null 2>&1
echo "run exit $rc; end $(uptime)" | tee -a "$OUT/env.txt"
exit $rc
