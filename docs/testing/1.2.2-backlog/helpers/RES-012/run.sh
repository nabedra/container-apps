#!/usr/bin/env bash
# RES-012 live run. Usage: run.sh product|mutant OUT_DIR
#   product: NCA_BIN (default ~/nca123/rel/CURRENT) is the daemon.
#   mutant : ~/nca123/rel/mut-RES-012 is the daemon, built with
#              ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/RES-012/no-memory-limit.patch ~/nca123/rel/mut-RES-012 4d75c7d5
#            (the commit the product binary was built from); the same check.py runs and is expected to fail.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh four-machine cluster is made and, unless
# KEEP=1, removed afterwards. Needs python:3.14-slim-trixie in the local Docker, gcc, and `sudo -n dmesg`.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res012} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
export RES012_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-RES-012
else
    export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
fi
export NCA_BIN_USED=$NCA_BIN
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
    "$LIVE" clean >"$OUT/clean.log" 2>&1
    "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -n 5 "$OUT/prepare.log"; exit 2; }
    "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -n 5 "$OUT/enroll.log" | sed -E 's/nca_v1[A-Za-z0-9._-]+/[key]/g'; exit 2; }
fi
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git -C "$SELF" rev-parse HEAD; cat /proc/loadavg; docker version --format 'host docker {{.Server.Version}}'; uname -r; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
cut -c1-1200 "$OUT/run.log" | grep -E "CHECK|END|Traceback|Error" | tail -n 60
if [ -z "${KEEP:-}" ]; then
    "$LIVE" clean >/dev/null 2>&1
fi
exit "$rc"
