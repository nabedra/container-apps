#!/usr/bin/env bash
# REC-013 live run. Usage: run.sh product|mutant OUT_DIR
#   product: a fresh three-machine cluster (up.sh), then prep.py (deploy, placement, one normal start measured: it fixes the
#            start and readiness time), then check.py (five faults on the engine of m2). SKIP_UP=1 reuses the running
#            cluster and the prep.json already in OUT_DIR/prep/ (nothing is measured again).
#   mutant:  the daemon is ~/nca123/rel/mut-REC-013, built from helpers/COR-068/never-restart-exited.patch:
#              ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/COR-068/never-restart-exited.patch ~/nca123/rel/mut-REC-013 4d75c7d5
#            a fresh cluster; prep.json is the product's (PREP=path); only the first fault (a restart) is run.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
export REC013_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-REC-013 REC013_PLAN=restart
    : "${PREP:?mutant: PREP=path of prep.json of the product run}"
else
    export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
fi
export NCA_BIN_USED=$NCA_BIN
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${SKIP_UP:-}" ]; then
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
    bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
    if [ "$MODE" = product ]; then
        (cd "$SELF" && "$PY" prep.py "$OUT/prep") || exit 2
    fi
fi
[ "$MODE" = product ] && export PREP=$OUT/prep/prep.json
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m2" docker version --format 'machine docker {{.Server.Version}}'; } >"$OUT/env.txt" 2>&1
cp "$PREP" "$OUT/prep.json" 2>/dev/null || true
(cd "$SELF" && "$PY" check.py) >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
cut -c1-1100 "$OUT/run.log" | grep -E "CHECK|PARAMS|PLACEMENT|FAULT|OUTAGE|CADENCE|CONTAINER_IDS|END|Traceback|Error|exit" | tail -150
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
