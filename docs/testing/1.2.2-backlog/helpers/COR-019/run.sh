#!/usr/bin/env bash
# COR-019: one lane. For every CASE a fresh 4-machine cluster (live prepare && enroll), the check, and the cleanup.
# The lanes of a run are separate processes with their own prefix and subnet.
#
#   LIVE_PREFIX=nca-bl-cor019-a LIVE_SUBNET_PREFIX=172.31.243 run.sh OUT_DIR CASE...
#   CASE is leave:SEED or drain:SEED. Results of a case go to OUT_DIR/<mode>-<seed>/.
# env: LIVE_CLONE, NCA_BIN, COR019_OBSERVE_S, COR019_KEEP=1 (leave the last cluster up).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:?} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?} LIVE_CLONE=${LIVE_CLONE:-t9}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-dffcb3e0}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR CASE...}")
shift
LIVE=$HOME/nca123/bin/live
export PYTHONPATH=$REPO/sdk/python/src
mkdir -p "$OUT"
rc=0

wait_load() { # a 1-minute load below 12 before each case, 30 minutes at most
    local i
    for i in $(seq 60); do
        awk '{exit !($1 < 12)}' /proc/loadavg && return 0
        sleep 30
    done
    echo "load still not below 12 after 30 minutes: $(uptime)"
}

for case in "$@"; do
    mode=${case%:*}
    seed=${case#*:}
    dir=$OUT/$mode-$seed
    mkdir -p "$dir"
    "$LIVE" clean >/dev/null 2>&1
    wait_load
    {
        echo "case $mode seed $seed prefix $LIVE_PREFIX subnet $LIVE_SUBNET_PREFIX.0/24"
        echo "start $(date -u +%FT%TZ) $(uptime)"
        echo "commit $(git -C "$REPO" rev-parse HEAD)"
        echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "C: $(df -h /mnt/c | tail -1)"
        python3 --version
        echo "docker $(docker version --format '{{.Server.Version}}'); kernel $(uname -r); $(nproc) CPUs"
    } >"$dir/env.txt" 2>&1
    if ! { "$LIVE" prepare && "$LIVE" enroll; } >"$dir/up.log" 2>&1; then
        echo "up exit 2" >>"$dir/env.txt"
        echo "$case: the cluster did not come up: $(tail -3 "$dir/up.log")"
        rc=2
        "$LIVE" clean >/dev/null 2>&1
        continue
    fi
    for m in m1 m2 m3 m4; do
        echo "$m $(docker exec "$LIVE_PREFIX-$m" nca --version) sha256 $(docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | cut -c1-16)"
    done >>"$dir/env.txt"
    echo "cluster up $(uptime)" >>"$dir/env.txt"
    python3 "$HERE/check.py" "$mode" "$seed" "$dir" >"$dir/stdout.log" 2>&1
    code=$?
    { echo "check exit $code"; echo "end $(date -u +%FT%TZ) $(uptime)"; } >>"$dir/env.txt"
    echo "$case: check exit $code; $(tail -1 "$dir/stdout.log")"
    [ "$code" = 0 ] || rc=1
    for m in m1 m2 m3 m4; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-unix 2>/dev/null |
            grep -iE "drain|leav|left|preempt|jobs|release|WARN|ERROR" | gzip >"$dir/journal-$m.txt.gz"
    done
    if [ "${COR019_KEEP:-0}" != 1 ]; then
        "$LIVE" clean >/dev/null 2>&1
        rm -rf "$LIVE_WORK"
    fi
done
echo "lane $LIVE_PREFIX exit $rc"
exit $rc
