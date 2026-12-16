#!/usr/bin/env bash
# FT-017 live run. Usage: run.sh product|mutant OUT_DIR
#   product: ~/nca123/rel/nca-99c364ed
#   mutant:  ~/nca123/rel/mut-FT-017, built with ~/nca123/bin/mutant from ./rewrite-in-place-99c364ed.patch at 99c364ed
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh five-machine cluster is made for
# every run and removed afterwards unless KEEP=1. Exit 0 when every check holds. About 20 minutes.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
export FT017_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-FT-017; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}; fi
export NCA_BIN_USED=$NCA_BIN
mkdir -p "$OUT"
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -8 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m4" docker version --format 'machine docker {{.Server.Version}}'; } >"$OUT/env.txt" 2>&1
"$PY" "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
# the journal of m4 (the daemon's own lines) is kept in journal.txt.gz by check.py; the machine's journal after the run:
cut -c1-900 "$OUT/run.log" | grep -E "CHECK|T0_FULL|RESTART|FREE_SUMMARY|JOURNAL_SUMMARY|HEAL|END|Traceback|Error" | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
