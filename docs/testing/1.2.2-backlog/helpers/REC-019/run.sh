#!/usr/bin/env bash
# REC-019 live run. Usage: run.sh product|mutant OUT_DIR
#   product: a fresh cluster of three machines (up.sh: m1 init, m2 joined with --ingress, m3 a controller), setup.py (two apps,
#            one route each, three pods each), check.py (the faults of REC019_PLAN on machine 1).
#            SKIP_UP=1 uses the cluster that is already running (up.sh and setup.py are not called again).
#   mutant:  the daemon is ~/nca123/rel/mut-REC-019, a debug build of 4d75c7d5 plus post-only-on-change.patch:
#              ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/REC-019/post-only-on-change.patch ~/nca123/rel/mut-REC-019 4d75c7d5
#            a fresh cluster of the same prefix (run `live clean` or `up.sh LOG clean` first); default plan a1 a2 a3 e1 b1.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec019} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t10}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
export REC019_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-REC-019
    export REC019_PLAN=${REC019_PLAN:-a1 a2 a3 e1 b1}
else
    export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-4d75c7d5}
fi
mkdir -p "$OUT"
if [ -z "${SKIP_UP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
    FRESH=1 "$PY" "$SELF/setup.py" "$OUT" 2>&1 | tee "$OUT/setup.log" | tail -3
fi
"$PY" "$SELF/check.py" 2>&1 | tee -a "$OUT/check.out" | grep -E 'CHECK|END|TOTALS|REPAIR|ERROR|DAEMON|CUT' | cut -c1-400
exit "${PIPESTATUS[0]}"
