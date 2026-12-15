#!/usr/bin/env bash
# EDGE-001 live run. Usage: run.sh product|control OUT_DIR
#   product: NCA_BIN (default ~/nca123/rel/nca-4d75c7d5), the product binary.
#   control: ~/nca123/rel/mut-EDGE-001, built with ~/nca123/bin/mutant from two-acks-to-commit.patch (ref 4d75c7d5).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh cluster of one machine is made for
# every run (up.sh) and removed afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.245} LIVE_CLONE=${LIVE_CLONE:-t4}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-001; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-4d75c7d5}; fi
export EDGE001_MODE=$MODE
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
mkdir -p "$OUT"
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" nca --version; "$PY" --version; } >"$OUT/env.txt" 2>&1
"$PY" "$SELF/check.py" "$OUT" >"$OUT/check.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/check.log"
cut -c1-400 "$OUT/check.log" | grep -E "^CHECK|SUMMARY|Traceback|Error|exit " | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
