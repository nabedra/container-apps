#!/usr/bin/env bash
# CON-018. Brings up its own cluster for each part and takes it down again:
#   live   3 machines (controllers), one rollout with one rotation   -> OUT_DIR/live
#   seeds  6 machines (3 controllers, 3 workers), 50 seeds           -> OUT_DIR/seeds
#
#   export LIVE_PREFIX=nca-bl-con018 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t6
#   bash run.sh OUT_DIR [live] [seeds]
#
# CON018_LIVE_SEEDS (default 1001), CON018_SEEDS (1-50), CON018_PARALLEL (5): see check.py.
set -uo pipefail
export PYTHONDONTWRITEBYTECODE=1
here=$(cd "$(dirname "$0")" && pwd)
out=$(realpath -m "$1")
shift
parts=${*:-live seeds}
mkdir -p "$out"
status=0

gate() { # wait up to 30 minutes (CON018_GATE_SECONDS) for a 1 minute load below 12, then go on anyway
    local end=$((SECONDS + ${CON018_GATE_SECONDS:-1800}))
    while [ $SECONDS -lt $end ]; do
        awk '{exit !($1 < 12)}' /proc/loadavg && return
        sleep 30
    done
    echo "load gate: still $(cut -d' ' -f1 /proc/loadavg) after ${CON018_GATE_SECONDS:-1800} s, starting anyway"
}

for part in $parts; do
    case $part in
    live) machines=3 seeds=${CON018_LIVE_SEEDS:-1001} parallel=1 sample=0.5 ;;
    seeds) machines=6 seeds=${CON018_SEEDS:-1-50} parallel=${CON018_PARALLEL:-5} sample=1 ;;
    *) echo "unknown part $part" >&2; exit 2 ;;
    esac
    dir=$out/$part
    mkdir -p "$dir"
    rm -f "$dir"/*.jsonl "$dir"/*.json "$dir"/*.gz
    gate
    echo "$part: start $(date -u +%FT%TZ) $(uptime)" | tee "$dir/env.txt"
    bash "$here/cluster.sh" up "$machines" "$dir" 2>&1 | tee -a "$dir/env.txt"
    if [ "${PIPESTATUS[0]}" != 0 ]; then
        echo "$part: the cluster did not come up" | tee -a "$dir/env.txt"
        bash "$here/cluster.sh" down "$dir"
        echo "$part exit 2" >"$dir/exit.txt"
        status=2
        continue
    fi
    m1=$LIVE_PREFIX-m1
    {
        echo "commit $(git -C "$here" rev-parse HEAD)"
        echo "binary $(docker exec "$m1" sha256sum /usr/local/bin/nca | cut -d' ' -f1) $(docker exec "$m1" nca --version)"
        echo "kernel $(uname -r), $(nproc) CPUs, $(awk '/MemTotal/ {printf "%.1f", $2/1048576}' /proc/meminfo) GiB"
        echo "docker host $(docker version --format '{{.Server.Version}}'), machine $(docker exec "$m1" docker version --format '{{.Server.Version}}')"
        echo "python $(python3 --version)"
        echo "drive start $(date -u +%FT%TZ) $(uptime)"
    } | tee -a "$dir/env.txt"
    names=$(seq -s, -f 'm%g' 1 "$machines")
    CON018_PART=$part CON018_MACHINES=$names CON018_SEEDS=$seeds CON018_PARALLEL=$parallel CON018_SAMPLE=$sample \
        python3 -u "$here/check.py" "$dir" 2>&1 | tee "$dir/check.log"
    check=${PIPESTATUS[0]}
    echo "drive end $(date -u +%FT%TZ) $(uptime)" | tee -a "$dir/env.txt"
    bash "$here/cluster.sh" down "$dir"
    python3 "$here/analyze.py" "$dir"
    judge=$?
    echo "$part check exit $check" | tee "$dir/exit.txt"
    echo "$part analyze exit $judge" | tee -a "$dir/exit.txt"
    [ "$check" = 0 ] && [ "$judge" = 0 ] || status=1
done
exit $status
