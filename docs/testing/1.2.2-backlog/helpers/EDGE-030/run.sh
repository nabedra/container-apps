#!/usr/bin/env bash
# EDGE-030 live run. Usage: run.sh product|control|cycle OUT_DIR
#   cycle: the product binary, cycle.py instead of check.py (what `nca stop` and `nca start` change by themselves).
#   product: NCA_BIN (default ~/nca123/rel/nca-e7c08286), the product binary.
#   control: ~/nca123/rel/mut-EDGE-030, built with ~/nca123/bin/mutant from no-state-check.patch (ref e7c08286).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh set of five machines is made for every
# run (up.sh) and removed afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge030} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control|cycle OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control|cycle OUT_DIR}")
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-030; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-e7c08286}; fi
mkdir -p "$OUT"
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; python3 --version; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" nca --version; } >"$OUT/env.txt" 2>&1
if [ "$MODE" = cycle ]; then SCRIPT=cycle.py; else SCRIPT=check.py; fi
python3 "$SELF/$SCRIPT" "$OUT" >"$OUT/check.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/check.log"
cut -c1-420 "$OUT/check.log" | grep -E "^(PASS|FAIL)|assertions hold|Traceback|Error|exit " | tail -120
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
