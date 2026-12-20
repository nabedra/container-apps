#!/usr/bin/env bash
# EDGE-025 runner. Usage: run.sh product|control OUT_DIR
#   One fixture: part L on a cluster of 1 machine (checkl.py), then the machines join and part A runs on 3 controllers
#   and a worker (check.py).
#   product: ~/nca123/rel/nca-2d68f36e (override with NCA_BIN), the tree's own SDK.
#   control: ~/nca123/rel/mut-EDGE-025, built first with
#            ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-025/accept-zero.patch ~/nca123/rel/mut-EDGE-025 2d68f36e
#            (3 hunks: issue_join, put_v2_token, the CLI check) and a copy of sdk/python/src (cp -rL) in which machines.invite no longer refuses max_uses < 1.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE. The cluster is made for the run and removed afterwards unless KEEP=1.
# Exit 0 when every judged line of both parts holds; the control exits non-zero.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge025} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
REPO=$(cd "$SELF/../../../../.." && pwd)
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-025; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2d68f36e}; fi
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
mkdir -p "$OUT"
down() {
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    rm -rf "$LIVE_WORK"
}
SDKCOPY=""
if [ "$MODE" = control ]; then
    SDKCOPY=$(mktemp -d "$HOME/nca123/live-$LIVE_PREFIX-sdk.XXXXXX")
    cp -rL "$REPO/sdk/python/src/." "$SDKCOPY/"
    sed -i 's/ or max_uses < 1:/:/' "$SDKCOPY/nabedra_container_apps/_machines.py"
    diff -u "$REPO/sdk/python/src/nabedra_container_apps/_machines.py" "$SDKCOPY/nabedra_container_apps/_machines.py" >"$OUT/sdk-control.diff"
    export NCA_SDK_SRC=$SDKCOPY
fi
cleanup() { [ -n "$SDKCOPY" ] && rm -rf "$SDKCOPY"; return 0; }
trap cleanup EXIT
[ -n "${REUSE:-}" ] || down
[ -n "${REUSE:-}" ] || bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{
    git -C "$REPO" rev-parse HEAD
    echo "mode $MODE"
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    python3 --version
    uname -r
} >"$OUT/env.txt" 2>&1
cd "$SELF"
if [ -z "${SKIP_L:-}" ]; then
    python3 checkl.py "$OUT/L" --mode "$MODE" >"$OUT/L.stdout.log" 2>&1
    rcl=$?
    echo "exit $rcl" >>"$OUT/L.stdout.log"
else
    rcl=0   # SKIP_L=1: only part A is run again (the harness fault of a first run was in part A)
fi
bash "$SELF/up.sh" "$OUT/up.log" grow || { tail -5 "$OUT/up.log"; rca=2; }
if [ -z "${rca:-}" ]; then
    python3 check.py "$OUT/A" --mode "$MODE" >"$OUT/A.stdout.log" 2>&1
    rca=$?
    echo "exit $rca" >>"$OUT/A.stdout.log"
fi
uptime >>"$OUT/env.txt"
for p in L A; do
    echo "--- part $p"
    grep -E '^.{0,40}(FAIL|HARNESS)|Traceback|expectations judged|^  [A-Z0-9]+: ' "$OUT/$p.stdout.log" | cut -c1-300 | tail -40
done
if [ -z "${KEEP:-}" ]; then down; fi
[ "$rcl" = 0 ] && [ "$rca" = 0 ]
