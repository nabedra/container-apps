#!/usr/bin/env bash
# EDGE-204: the full run on the product binary, then the control on the mutant, each on a new cluster of 4 Docker machines
# (controllers m1, m2, m4, worker m3). Usage: bash run.sh [full|control|both]   (default both)
# The control binary is built first when it does not exist:
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-204/skip-reference-checks.patch ~/nca123/rel/mut-EDGE-204 9aa443fe
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-204/skip-reference-and-pin-checks.patch ~/nca123/rel/mut-EDGE-204-pin 9aa443fe
# Leaves nothing behind except the mutant binaries, which are deleted by hand at the end.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge204} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
ASSETS=$HERE/../../evidence/assets/EDGE-204
PRODUCT=$HOME/nca123/rel/nca-9aa443fe
MUT=$HOME/nca123/rel/mut-EDGE-204
MUT2=$HOME/nca123/rel/mut-EDGE-204-pin
PY=${PY:-python3}
which=${1:-both}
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

if [ "$which" = full ] || [ "$which" = both ]; then
    OUT=$ASSETS/run
    cluster_up "$OUT" "$PRODUCT" || exit 2
    "$PY" "$HERE/check.py" --out "$OUT" >"$OUT/run.log" 2>&1
    echo "full run exit $?" | tee -a "$OUT/uptime.txt"
    tail -8 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
fi

if [ "$which" = control ] || [ "$which" = both ]; then
    OUT=$ASSETS/control
    [ -x "$MUT" ] || ~/nca123/bin/mutant "$HERE/skip-reference-checks.patch" "$MUT" 9aa443fe || exit 2
    cluster_up "$OUT" "$MUT" || exit 2
    "$PY" "$HERE/check.py" --out "$OUT" >"$OUT/run.log" 2>&1
    echo "control exit $?" | tee -a "$OUT/uptime.txt"
    tail -12 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
fi

if [ "$which" = control2 ]; then
    OUT=$ASSETS/control2
    [ -x "$MUT2" ] || ~/nca123/bin/mutant "$HERE/skip-reference-and-pin-checks.patch" "$MUT2" 9aa443fe || exit 2
    cluster_up "$OUT" "$MUT2" || exit 2
    "$PY" "$HERE/check.py" --out "$OUT" --only live >"$OUT/run.log" 2>&1
    echo "control2 exit $?" | tee -a "$OUT/uptime.txt"
    tail -12 "$OUT/run.log" | cut -c1-300
    cluster_down "$OUT"
fi
