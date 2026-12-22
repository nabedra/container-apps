#!/usr/bin/env bash
# CON-008 on Docker machines of this host. Makes its clusters, runs, judges, removes them.
# Usage: bash run.sh OUT_DIR                 the whole run: the seeded part on 6 machines, then the live part on 3
#        PART=seeded|live bash run.sh OUT_DIR
# A smaller run (harness work only): SEEDS=1 BURSTS=5 LIVE_BURSTS=2 QUIET=0.
# Writes only below OUT_DIR; prints no key; exits 1 when a part fails.
set -uo pipefail
OUT=${1:?usage: run.sh OUT_DIR}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-con008} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99} PYTHONDONTWRITEBYTECODE=1
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
mkdir -p "$OUT"
rc_all=0

quiet() { # wait up to 30 min for a 1-minute load below 8 (QUIET=0: harness work only)
    local i
    [ "${QUIET:-1}" = 1 ] || { echo "no wait for a quiet host (harness work): $(uptime)"; return; }
    for i in $(seq 60); do
        awk '{exit !($1 < 8)}' /proc/loadavg && { echo "quiet after $(((i - 1) * 30)) s: $(uptime)"; return; }
        sleep 30
    done
    echo "not quiet after 30 min, running anyway: $(uptime)"
}

part() { # part NAME FLEET_SIZE workers driver-arguments...
    local name=$1 size=$2 workers=$3 dir=$OUT/$1 m
    shift 3
    export FLEET_SIZE=$size
    mkdir -p "$dir"
    {
        date -u
        uptime
        echo "commit $(git -C "$HERE" rev-parse HEAD)"
        echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        python3 --version
        docker --version
        uname -r
        echo "nproc $(nproc)"
        df -h /mnt/c | tail -1
    } >"$dir/env.txt" 2>&1
    bash "$HERE/../shared/fleet.sh" clean >"$dir/clean-before.log" 2>&1
    if ! nice -n 19 bash "$HERE/../shared/fleet.sh" up "$dir/fleet-up.log" ||
        ! python3 "$HERE/setup_cluster.py" --workers "$workers" >"$dir/setup.log" 2>&1; then
        tail -n 8 "$dir/fleet-up.log" "$dir/setup.log"
        bash "$HERE/../shared/fleet.sh" clean >"$dir/clean.log" 2>&1
        echo "$name setup exit 2" | tee -a "$dir/env.txt"
        rc_all=1
        return
    fi
    quiet | tee -a "$dir/env.txt"
    echo "counted part starts: $(uptime)" >>"$dir/env.txt"
    # the controllers' journals are followed while the part runs, so that no line is rotated away
    local followers=()
    for m in m1 m2 m3; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u nca -f -n all -o short-precise 2>/dev/null |
            grep --line-buffered -E 'SCHED pass|WARN|ERROR|panic' >"$dir/journal-$m.txt" &
        followers+=($!)
    done
    python3 "$HERE/driver.py" --out "$dir" "$@" >"$dir/run.log" 2>&1
    echo "driver exit $?" | tee -a "$dir/env.txt"
    echo "counted part ends: $(uptime)" >>"$dir/env.txt"
    sleep 3
    for m in m1 m2 m3; do
        docker exec "$LIVE_PREFIX-$m" pkill -x journalctl >/dev/null 2>&1
    done
    wait "${followers[@]}" 2>/dev/null
    for m in m1 m2 m3; do
        sed -E 's/(nca_[A-Za-z0-9_.-]{12,})/REDACTED/g' "$dir/journal-$m.txt" | gzip >"$dir/journal-$m.txt.gz"
        rm -f "$dir/journal-$m.txt"
    done
    python3 "$HERE/analyze.py" "$dir" --journals "$dir"/journal-m*.txt.gz >"$dir/analyze.log" 2>&1
    local rc=$?
    echo "analyze exit $rc" | tee -a "$dir/env.txt"
    [ $rc = 0 ] || rc_all=1
    tail -n 40 "$dir/analyze.log" | cut -c1-500
    bash "$HERE/../shared/fleet.sh" clean >"$dir/clean.log" 2>&1
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "^$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX")" | tee -a "$dir/env.txt"
}

PART=${PART:-all}
[ "$PART" = live ] || part seeded 6 m4,m5,m6 --machines m1,m2,m3,m4,m5,m6 --seeds "${SEEDS:-1-50}" --wave "${WAVE:-5}" --bursts "${BURSTS:-100}"
[ "$PART" = seeded ] || part live 3 "" --machines m1,m2,m3 --seeds 1001 --wave 1 --bursts "${LIVE_BURSTS:-30}" --settle-each
exit $rc_all
