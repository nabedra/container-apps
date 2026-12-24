#!/usr/bin/env bash
# EDGE-010, second attempt on f9505e7c: an idle diagnosis of state_meta, the full run on the product binary, then the control on the mutant, each
# on a new cluster of 4 Docker machines (controllers m1, m2, m4, worker m3). Usage: bash run.sh [idle|full|control]   (one part per call)
# The control binary is built first when it does not exist:
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-010/ignore-unknown-fields.patch ~/nca123/rel/mut-EDGE-010 f9505e7c
# Leaves nothing behind except the mutant binary, which is deleted by hand at the end.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge010} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t14}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
ASSETS=$HERE/../../evidence/assets/EDGE-010/rerun
PRODUCT=$HOME/nca123/rel/nca-f9505e7c
MUT=$HOME/nca123/rel/mut-EDGE-010
PY=${PY:-python3}
which=${1:?idle, full or control}
mkdir -p "$ASSETS"

cluster_up() {  # $1 = output dir, $2 = binary
    mkdir -p "$1"
    export NCA_BIN=$2
    { date -u; uptime; "$PY" --version; git -C "$ROOT" rev-parse HEAD; sha256sum "$NCA_BIN" | cut -c1-64; } >"$1/uptime.txt" 2>&1
    for try in 1 2 3; do
        ~/nca123/bin/live prepare >"$1/prepare.log" 2>&1 && ~/nca123/bin/live enroll >"$1/enroll.log" 2>&1 && return 0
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

if [ "$which" = idle ]; then
    OUT=$ASSETS/idle-meta
    cluster_up "$OUT" "$PRODUCT" || exit 2
    "$PY" "$HERE/idle_meta.py" --out "$OUT/idle-meta.log" --seconds 600 >"$OUT/run.log" 2>&1
    echo "idle exit $?" | tee -a "$OUT/uptime.txt"
    cut -c1-400 "$OUT/idle-meta.log" | head -30
    cluster_down "$OUT"
fi

if [ "$which" = full ]; then
    OUT=$ASSETS/run
    cluster_up "$OUT" "$PRODUCT" || exit 2
    "$PY" "$HERE/check.py" --out "$OUT" >"$OUT/run.log" 2>&1
    echo "full run exit $?" | tee -a "$OUT/uptime.txt"
    tail -8 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
fi

if [ "$which" = control ]; then
    OUT=$ASSETS/control
    [ -x "$MUT" ] || ~/nca123/bin/mutant "$HERE/ignore-unknown-fields.patch" "$MUT" f9505e7c || exit 2
    cluster_up "$OUT" "$MUT" || exit 2
    "$PY" "$HERE/check.py" --out "$OUT" --control >"$OUT/run.log" 2>&1
    echo "control exit $?" | tee -a "$OUT/uptime.txt"
    tail -12 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
fi
