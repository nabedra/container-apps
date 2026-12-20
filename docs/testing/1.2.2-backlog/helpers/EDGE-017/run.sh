#!/usr/bin/env bash
# EDGE-017 runner. Usage: run.sh A|L product|control OUT_DIR [pilot]
#   A: cluster of 3 controllers and a worker (the fixture's prepare and enroll), check.py.
#   L: cluster of 1 machine (up1.sh), checkl.py.
#   product: ~/nca123/rel/nca-2d68f36e (override with NCA_BIN).
#   control: ~/nca123/rel/mut-EDGE-017, built first with
#            ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-017/clamp-to-newest.patch ~/nca123/rel/mut-EDGE-017 2d68f36e
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). The cluster is made for the run and removed
# afterwards unless KEEP=1; REUSE=1 runs on the cluster a KEEP=1 run left (the pilot). Exit 0 when every judged line holds; the control exits 1.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PART=${1:?usage: run.sh A|L product|control OUT_DIR [pilot]}
MODE=${2:?usage: run.sh A|L product|control OUT_DIR [pilot]}
OUT=$(realpath -m "${3:?usage: run.sh A|L product|control OUT_DIR [pilot]}")
PILOT=${4:-}
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-017; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2d68f36e}; fi
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
mkdir -p "$OUT"
cd "$SELF/../../../../.."
down() {
    if [ "$PART" = L ]; then bash "$SELF/up1.sh" "$OUT/clean.log" clean >/dev/null 2>&1; fi
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    rm -rf "$LIVE_WORK"
}
[ -n "${REUSE:-}" ] || down
if [ -n "${REUSE:-}" ]; then
    echo "reusing the cluster of the pilot" >"$OUT/up.log"
elif [ "$PART" = L ]; then
    bash "$SELF/up1.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
else
    { git rev-parse HEAD; uptime; } >"$OUT/up.log"
    nice -n 19 "$HOME/nca123/bin/live" prepare >>"$OUT/up.log" 2>&1 && nice -n 19 "$HOME/nca123/bin/live" enroll >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
fi
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{
    git rev-parse HEAD
    echo "mode $PART $MODE"
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    python3 --version
    uname -r
} >"$OUT/env.txt" 2>&1
cd "$SELF"
if [ "$PART" = L ]; then SCRIPT=checkl.py; else SCRIPT=check.py; fi
python3 "$SCRIPT" "$OUT" --mode "$MODE" ${PILOT:+--pilot} >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
uptime >>"$OUT/env.txt"
grep -E '^FAIL|HARNESS|Traceback|expectations judged|^  [A-Z0-9]+: ' "$OUT/stdout.log" | cut -c1-300 | tail -40
if [ -z "${KEEP:-}" ]; then down; fi
exit "$rc"
