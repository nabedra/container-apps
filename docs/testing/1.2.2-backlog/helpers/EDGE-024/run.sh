#!/usr/bin/env bash
# EDGE-024 live run. Usage: run.sh product|mutant OUT_DIR
#   product: NCA_BIN (default: the binary ~/nca123/rel/CURRENT names)
#   mutant:  ~/nca123/rel/mut-EDGE-024, built with
#            ~/nca123/bin/mutant helpers/EDGE-024/accept-shrink.patch ~/nca123/rel/mut-EDGE-024 4d75c7d5
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh cluster (the fixture's 4 Docker
# machines) is made for every run and removed afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge024} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-python3}
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-024; else export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}; fi
export EDGE024_LABEL=$MODE
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
"$LIVE" clean >/dev/null 2>&1
{ "$LIVE" prepare && "$LIVE" enroll; } >"$OUT/bringup.log" 2>&1 || { tail -5 "$OUT/bringup.log"; exit 2; }
REPO=$(cd "$HERE/../../../../.." && pwd)
{
    echo "mode $MODE"; echo "commit $(git -C "$REPO" rev-parse HEAD)"
    echo "binary $NCA_BIN"; sha256sum "$NCA_BIN"
    uptime
    echo "host docker $(docker version --format '{{.Server.Version}}')"
    echo "python $($PY --version)"
    echo "host fs"; df -B1 --output=avail,size,target / | cat
} >"$OUT/env.txt" 2>&1
export PYTHONPATH=$REPO/sdk/python/src
"$PY" "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
echo "check exit $rc" >>"$OUT/env.txt"
uptime >>"$OUT/env.txt"
if [ -z "${KEEP:-}" ]; then "$LIVE" clean >/dev/null 2>&1; fi
exit "$rc"
