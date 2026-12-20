#!/usr/bin/env bash
# EDGE-014 runner. Usage: run.sh product|control OUT_DIR
#   product: ~/nca123/rel/nca-2d68f36e (override with NCA_BIN).
#   control: ~/nca123/rel/mut-EDGE-014, built first with
#            ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-014/no-env-length-check.patch ~/nca123/rel/mut-EDGE-014 2d68f36e
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). The cluster (3 controllers and a worker) is made for the
# run and removed afterwards unless KEEP=1; REUSE=1 runs on the cluster a KEEP=1 run left. Exit 0 when every judged line
# holds; the control exits 1.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge014} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-014; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2d68f36e}; fi
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
mkdir -p "$OUT"
cd "$SELF/../../../../.."
down() {
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    rm -rf "$LIVE_WORK"
}
if [ -z "${REUSE:-}" ]; then
    down
    { git rev-parse HEAD; uptime; } >"$OUT/up.log"
    nice -n 19 "$HOME/nca123/bin/live" prepare >>"$OUT/up.log" 2>&1 && nice -n 19 "$HOME/nca123/bin/live" enroll >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
else
    echo "reusing the cluster of an earlier run" >"$OUT/up.log"
fi
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{
    git rev-parse HEAD
    echo "mode $MODE"
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    python3 --version
    uname -r
} >"$OUT/env.txt" 2>&1
cd "$SELF"
nice -n 5 python3 check.py "$OUT" --mode "$MODE" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
uptime >>"$OUT/env.txt"
grep -E '^\[.*\] FAIL|HARNESS|Traceback|expectations judged|^  [A-Z0-9]+: |Error' "$OUT/stdout.log" | cut -c1-330 | tail -60
if [ -z "${KEEP:-}" ]; then down; fi
exit "$rc"
