#!/usr/bin/env bash
# EDGE-006 live run. Usage: run.sh product|control OUT_DIR
#   product: five-controller cluster (up.sh), ~/nca123/rel/nca-99c364ed (override with NCA_BIN), then run.py.
#   control: the same on ~/nca123/rel/mut-EDGE-006 (promote-after-removal.patch, built with
#            ~/nca123/bin/mutant on ref 99c364ed).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh cluster is made for the run and
# removed afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t18}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-006; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}; fi
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
mkdir -p "$OUT"
cd "$SELF/../../../../.."
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" nca --version; "$PY" --version; } >"$OUT/env.txt" 2>&1
"$PY" "$SELF/run.py" "$OUT" "$MODE" >"$OUT/check.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/check.log"
grep -E '"ok": false|SUMMARY|Traceback|Error|exit ' "$OUT/check.log" | cut -c1-500 | tail -40
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
