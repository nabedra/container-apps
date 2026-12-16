#!/usr/bin/env bash
# RES-013 live run. Usage: run.sh product|mutant OUT_DIR
#   product: NCA_BIN (default ~/nca123/rel/CURRENT) is the daemon.
#   mutant : ~/nca123/rel/mut-RES-013 is the daemon, built with
#              ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/RES-013/no-cpu-limit.patch ~/nca123/rel/mut-RES-013 99c364ed
#            (the commit the product binary was built from); the same check.py runs and is expected to fail.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh four-machine cluster is made, with
# LIVE_CPUS cores of quota on each machine container (default 8: the fixture default of 2 would be below what the
# record needs), and, unless KEEP=1, removed afterwards. Needs gcc, the local images busybox:stable and the fixture's.
# SKIP_CLUSTER=1 uses the cluster that is already up (development only). RES013_TICKS overrides the 61 readings (development only).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t3}
export LIVE_CPUS=${LIVE_CPUS:-8}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
export RES013_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-RES-013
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
{ git -C "$SELF" rev-parse HEAD; cat /proc/loadavg; docker version --format 'host docker {{.Server.Version}}'; uname -r; uptime; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
grep -E " (CHECK|END|CONTROL|SLIDING|LOAD_WAIT|SAMPLING_DONE|BUSY_STOPPED) |Traceback|Error" "$OUT/run.log" | cut -c1-700 | tail -n 40
if [ -z "${KEEP:-}" ]; then
    "$LIVE" clean >/dev/null 2>&1
fi
exit "$rc"
