#!/usr/bin/env bash
# RES-019 second attempt: the counted run on the product binary (main), part (c) with the age limit set to 60 s through the
# configuration (age), and the negative control (control), each on a new cluster of 4 Docker machines (controllers m1, m2, m4,
# worker m3). Usage: bash run.sh main|age|control
# The mutant binary of the control is built from d5f7f1a8 with the patch next to this file:
#   ~/nca123/bin/mutant helpers/RES-019/no-count-limit.patch ~/nca123/rel/mut-RES-019 d5f7f1a8
# The age part runs on the product binary itself, on a cluster whose configuration has job_log_retention 60 s (up-age.sh).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res019} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t13}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
ASSETS=$HERE/../../evidence/assets/RES-019
PRODUCT=$HOME/nca123/rel/nca-d5f7f1a8
which=${1:?usage: run.sh main|age|control}
mkdir -p "$ASSETS/rerun"

cluster_up() {  # $1 = output dir, $2 = binary
    mkdir -p "$1"
    export NCA_BIN=$2
    { date -u; uptime; python3 --version; git -C "$ROOT" rev-parse HEAD; sha256sum "$NCA_BIN" | cut -c1-64; df -h / | tail -1; } >"$1/uptime.txt" 2>&1
    for try in 1 2 3; do
        nice -n 19 ~/nca123/bin/live prepare >"$1/prepare.log" 2>&1 && nice -n 19 ~/nca123/bin/live enroll >"$1/enroll.log" 2>&1 && return 0
        echo "cluster set-up try $try failed: $(tail -1 "$1/enroll.log")" | tee -a "$1/uptime.txt"
        ~/nca123/bin/live clean >/dev/null 2>&1
    done
    return 2
}
cluster_down() {  # $1 = output dir
    uptime >>"$1/uptime.txt"
    ~/nca123/bin/live clean >"$1/clean.log" 2>&1
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$1/uptime.txt"
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
}

case $which in
main)
    OUT=$ASSETS/rerun/run
    cluster_up "$OUT" "$PRODUCT" || exit 2
    nice -n 19 python3 "$HERE/check.py" --out "$OUT" >"$OUT/stdout.log" 2>&1
    echo "main run exit $?" | tee -a "$OUT/uptime.txt"
    tail -8 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
    ;;
age)
    OUT=$ASSETS/rerun/age
    mkdir -p "$OUT"
    export NCA_BIN=$PRODUCT
    { date -u; uptime; python3 --version; git -C "$ROOT" rev-parse HEAD; sha256sum "$NCA_BIN" | cut -c1-64; df -h / | tail -1; } >"$OUT/uptime.txt" 2>&1
    nice -n 19 bash "$HERE/up-age.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
    nice -n 19 python3 "$HERE/check.py" --out "$OUT" --part age >"$OUT/stdout.log" 2>&1
    echo "age run exit $?" | tee -a "$OUT/uptime.txt"
    tail -14 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
    ;;
control)
    OUT=$ASSETS/rerun/control
    MUT=$HOME/nca123/rel/mut-RES-019
    [ -x "$MUT" ] || exit 2
    cluster_up "$OUT" "$MUT" || exit 2
    nice -n 19 python3 "$HERE/check.py" --out "$OUT" --control >"$OUT/stdout.log" 2>&1
    echo "control exit $?" | tee -a "$OUT/uptime.txt"
    tail -12 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
    ;;
esac
