#!/usr/bin/env bash
# FT-013 live run. Usage: run.sh product|mutant OUT_DIR
#   mutant: ~/nca123/rel/mut-FT-013 is the daemon, built from failed-list-is-empty.patch with
#           ~/nca123/bin/mutant (ref 4d75c7d5, the commit the product binary was built from):
#             ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/FT-013/failed-list-is-empty.patch ~/nca123/rel/mut-FT-013 4d75c7d5
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh three-machine cluster is
# made for every run and removed afterwards unless KEEP=1. FT013_PARTS=stop,error,hang chooses the parts.
# Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
export FT013_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-FT-013; else export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}; fi
export NCA_BIN_USED=$NCA_BIN
mkdir -p "$OUT"
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m3" docker version --format 'machine docker {{.Server.Version}}'; } >"$OUT/env.txt" 2>&1
"$PY" "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
cut -c1-900 "$OUT/run.log" | grep -E "CHECK|TARGET|FAULT|DEPLOY|HEALED|CADENCE|CONTAINER_FATE|EVENTS_WINDOW|END|Traceback|Error" | tail -120
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
