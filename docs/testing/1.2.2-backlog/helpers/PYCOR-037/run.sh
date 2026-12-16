#!/usr/bin/env bash
# PYCOR-037: the full run on the real SDK, then the control on a patched copy of the SDK (setup and S1), each on a fresh cluster of
# 4 Docker machines (controllers m1, m2, m4, worker m3) with the binary ~/nca123/rel/nca-99c364ed. About 25 and 8 minutes.
# Usage: bash run.sh [full|control|both]     (default both). Leaves nothing behind: `live clean`, the mutant and the work dir are removed.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor037} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ASSETS=$HERE/../../evidence/assets/PYCOR-037
MUT=$HOME/nca123/rel/mut-PYCOR-037
PY=${PY:-python3}
which=${1:-both}
mkdir -p "$ASSETS"

cluster_up() {  # $1 = output dir
    mkdir -p "$1"
    { date -u; uptime; "$PY" --version; sha256sum "$NCA_BIN" | cut -c1-16; } >"$1/uptime.txt" 2>&1
    ~/nca123/bin/live prepare >"$1/prepare.log" 2>&1 || { tail -5 "$1/prepare.log"; return 2; }
    ~/nca123/bin/live enroll >"$1/enroll.log" 2>&1 || { tail -5 "$1/enroll.log"; ~/nca123/bin/live clean >/dev/null 2>&1; return 2; }
}
cluster_down() {  # $1 = output dir
    uptime >>"$1/uptime.txt"
    ~/nca123/bin/live clean >"$1/clean.log" 2>&1
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$1/uptime.txt"
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
}

if [ "$which" = full ] || [ "$which" = both ]; then
    OUT=$ASSETS/run
    cluster_up "$OUT" || exit 2
    "$PY" "$HERE/check.py" --out "$OUT" >"$OUT/run.log" 2>&1
    echo "full run exit $?" | tee -a "$OUT/uptime.txt"
    tail -6 "$OUT/run.log"
    cluster_down "$OUT"
fi

if [ "$which" = control ] || [ "$which" = both ]; then
    OUT=$ASSETS/control
    rm -rf "$MUT"
    cp -rL "$HERE/../../../../../sdk/python/src" "$MUT"
    "$PY" "$HERE/mutate.py" "$MUT" "$HERE/../../../../../sdk/python/src" >"$OUT.diff" 2>&1 || { cat "$OUT.diff"; rm -rf "$MUT"; exit 2; }
    cluster_up "$OUT" || { rm -rf "$MUT"; exit 2; }
    "$PY" "$HERE/check.py" --sdk "$MUT" --until S1 --out "$OUT" >"$OUT/run.log" 2>&1
    echo "control exit $?" | tee -a "$OUT/uptime.txt"
    tail -12 "$OUT/run.log"
    cluster_down "$OUT"
    rm -rf "$MUT"
    mv "$OUT.diff" "$OUT/mutant.diff"
fi
