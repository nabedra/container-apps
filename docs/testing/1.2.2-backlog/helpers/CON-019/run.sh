#!/usr/bin/env bash
# CON-019. Brings up its own cluster for each part and takes it down again:
#   live   3 machines (controllers), 2 clients x 20 rotations, seed 1001            -> OUT_DIR/live
#   seeds  5 machines (3 controllers, 2 workers), seeds 1-50, 4 clients x 100,       -> OUT_DIR/seeds
#          five seeds at a time (C019_PARALLEL), their bursts started together
#
#   export LIVE_PREFIX=nca-bl-con019 LIVE_SUBNET_PREFIX=172.31.234 LIVE_CLONE=t4
#   bash run.sh OUT_DIR [live] [seeds]
#
# Both parts judge a bound in time, so the driver runs under ~/nca123/locks/timed.lock and starts when
# the 1 minute load is below 8, or after 30 minutes (C019_GATE_SECONDS) of waiting. The cluster's start
# is outside the lock. C019_LIVE_SEEDS (1001) and C019_SEEDS (1-50) choose the seeds of a shake-out.
set -uo pipefail
export PYTHONDONTWRITEBYTECODE=1
here=$(cd "$(dirname "$0")" && pwd)

if [ "${1:-}" = --counted ]; then # inside the lock: wait for a quiet load, then drive
    dir=$2
    echo "lock held $(date -u +%FT%TZ), after $(($(date +%s) - $3)) s of waiting for it"
    end=$((SECONDS + ${C019_GATE_SECONDS:-1800}))
    waited=$SECONDS
    until awk '{exit !($1 < 8)}' /proc/loadavg; do
        [ $SECONDS -ge $end ] && { echo "load gate: still $(cut -d' ' -f1 /proc/loadavg) after ${C019_GATE_SECONDS:-1800} s, starting anyway"; break; }
        sleep 30
    done
    echo "load gate waited $((SECONDS - waited)) s"
    echo "drive start $(date -u +%FT%TZ) $(uptime)"
    python3 -u "$here/check.py" "$dir" 2>&1 | tee "$dir/check.log"
    check=${PIPESTATUS[0]}
    echo "drive end $(date -u +%FT%TZ) $(uptime)"
    exit "$check"
fi

out=$(realpath -m "$1")
shift
parts=${*:-live seeds}
mkdir -p "$out"
status=0

for part in $parts; do
    case $part in
    live) machines=3 seeds=${C019_LIVE_SEEDS:-1001} clients=2 rotations=20 parallel=1 ;;
    seeds) machines=5 seeds=${C019_SEEDS:-1-50} clients=4 rotations=100 parallel=${C019_PARALLEL:-5} ;;
    *) echo "unknown part $part" >&2; exit 2 ;;
    esac
    dir=$out/$part
    mkdir -p "$dir"
    rm -f "$dir"/*.jsonl "$dir"/*.json "$dir"/*.gz "$dir"/*.csv "$dir"/*.txt "$dir"/*.log
    echo "$part: start $(date -u +%FT%TZ) $(uptime)" | tee "$dir/env.txt"
    bash "$here/cluster.sh" up "$machines" "$dir" 2>&1 | tee -a "$dir/env.txt"
    if [ "${PIPESTATUS[0]}" != 0 ]; then
        echo "$part: the cluster did not come up" | tee -a "$dir/env.txt"
        bash "$here/cluster.sh" down
        echo "$part exit 2" >"$dir/exit.txt"
        status=2
        continue
    fi
    m1=$LIVE_PREFIX-m1
    {
        echo "commit $(git -C "$here" rev-parse HEAD)"
        echo "sdk tree $(git -C "$here" rev-parse HEAD:sdk/python/src), daemon tree $(git -C "$here" rev-parse HEAD:daemon)"
        echo "binary $(docker exec "$m1" sha256sum /usr/local/bin/nca | cut -d' ' -f1) $(docker exec "$m1" nca --version)"
        echo "kernel $(uname -r), $(nproc) CPUs, $(awk '/MemTotal/ {printf "%.1f", $2/1048576}' /proc/meminfo) GiB"
        echo "docker host $(docker version --format '{{.Server.Version}}'), machine $(docker exec "$m1" docker version --format '{{.Server.Version}}')"
        echo "python $(python3 --version)"
    } | tee -a "$dir/env.txt"
    names=$(seq -s, -f 'm%g' 1 "$machines")
    C019_PART=$part C019_MACHINES=$names C019_SEEDS=$seeds C019_CLIENTS=$clients C019_ROTATIONS=$rotations C019_PARALLEL=$parallel \
        flock "${C019_LOCK:-$HOME/nca123/locks/timed.lock}" timeout 5400 bash "$here/run.sh" --counted "$dir" "$(date +%s)" 2>&1 |
        tee "$dir/drive.log"
    check=${PIPESTATUS[0]}
    grep -E '^(lock held|load gate|drive )' "$dir/drive.log" >>"$dir/env.txt"
    rm -f "$dir/drive.log"
    for i in $(seq 1 "$machines"); do
        echo "m$i journal: $(docker exec "$LIVE_PREFIX-m$i" journalctl -u nca --no-pager 2>/dev/null | grep -c ' ERROR ') ERROR lines, $(docker exec "$LIVE_PREFIX-m$i" journalctl -u nca --no-pager 2>/dev/null | grep -c 'panicked') panics, $(docker exec "$LIVE_PREFIX-m$i" journalctl -u nca --no-pager 2>/dev/null | grep -c ' WARN ') WARN lines"
    done | tee -a "$dir/env.txt"
    [ -n "${C019_KEEP:-}" ] || bash "$here/cluster.sh" down
    python3 "$here/analyze.py" "$dir"
    judge=$?
    echo "$part check exit $check" | tee "$dir/exit.txt"
    echo "$part analyze exit $judge" | tee -a "$dir/exit.txt"
    [ "$check" = 0 ] && [ "$judge" = 0 ] || status=1
done
exit $status
