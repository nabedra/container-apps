#!/usr/bin/env bash
# COR-204 runner. Usage: run.sh product|control1|control2 OUT_DIR [check.py arguments...]
#   product:  ~/nca123/rel/nca-f9505e7c (override with NCA_BIN)
#   control1: ~/nca123/rel/mut-COR-204      built with  ~/nca123/bin/mutant helpers/COR-204/rollback-resolves-again.patch ~/nca123/rel/mut-COR-204 f9505e7c
#   control2: ~/nca123/rel/mut-COR-204-gen  built with  ~/nca123/bin/mutant helpers/COR-204/rollback-reuses-generation.patch ~/nca123/rel/mut-COR-204-gen f9505e7c
# A fresh cluster (the fixture's 3 controllers and a worker) is made for the run and removed afterwards unless KEEP=1;
# REUSE=1 runs on the cluster a KEEP=1 run left. Exit 0 when every judged line holds; a control exits 1.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor204} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control1|control2 OUT_DIR [check.py arguments]}
OUT=$(realpath -m "${2:?usage: run.sh product|control1|control2 OUT_DIR}")
shift 2
case $MODE in
product) export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-f9505e7c} ;;
control1) export NCA_BIN=$HOME/nca123/rel/mut-COR-204 ;;
control2) export NCA_BIN=$HOME/nca123/rel/mut-COR-204-gen ;;
*) echo "mode?" >&2; exit 2 ;;
esac
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
mkdir -p "$OUT"
cd "$SELF/../../../../.."
down() {
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    rm -rf "$LIVE_WORK"
}
[ -n "${REUSE:-}" ] || down
if [ -n "${REUSE:-}" ]; then
    echo "reusing the cluster" >"$OUT/up.log"
else
    { git rev-parse HEAD; uptime; } >"$OUT/up.log"
    nice -n 19 "$HOME/nca123/bin/live" prepare >>"$OUT/up.log" 2>&1 && nice -n 19 "$HOME/nca123/bin/live" enroll >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
fi
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{
    git rev-parse HEAD
    echo "mode $MODE binary $NCA_BIN"
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    python3 --version
    uname -r
} >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
uptime >>"$OUT/env.txt"
grep -E '\] FAIL |Traceback|Error|expectations judged|^  [A-Z0-9]+: ' "$OUT/stdout.log" | cut -c1-320 | tail -60
if [ -z "${KEEP:-}" ]; then down; fi
exit "$rc"
