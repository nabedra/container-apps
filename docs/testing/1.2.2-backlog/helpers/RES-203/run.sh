#!/usr/bin/env bash
# RES-203 live run. Usage: run.sh product|mutant OUT_DIR
#   product: NCA_BIN (default ~/nca123/rel/nca-99c364ed) is the daemon; stages cpu and mem, 10 trials.
#   mutant : ~/nca123/rel/mut-RES-203 is the daemon, built with
#              ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/RES-203/adj-for-non-burst.patch ~/nca123/rel/mut-RES-203 99c364ed
#            (the commit the product binary was built from); the same check.py runs, memory stage only, 4 trials; it is expected to fail the kill-order lines.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh four-machine cluster is made (2 CPUs and 3 GiB per machine container, the
# fixture's own values) and, unless KEEP=1, removed afterwards. The memory limit of the check is put on the machine container that hosts the pods, by
# `docker update`, never on the WSL host. Needs gcc, `sudo -n dmesg`, and the local images busybox:stable and the fixture's.
# SKIP_CLUSTER=1 uses the cluster that is already up (development only).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res203} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t17}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
export RES203_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-RES-203
    export RES203_TRIALS=${RES203_TRIALS:-4} RES203_STAGES=${RES203_STAGES:-mem}
else
    export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
    export RES203_TRIALS=${RES203_TRIALS:-10} RES203_STAGES=${RES203_STAGES:-cpu,mem}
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
grep -E " (CHECK|END|CPU_SUPPLEMENT|LIMIT|GATE_TIMEOUT) |Traceback|Error" "$OUT/run.log" | cut -c1-600 | tail -n 60
rm -rf "$OUT/image" "$OUT/filesample"
if [ -z "${KEEP:-}" ]; then
    "$LIVE" clean >/dev/null 2>&1
fi
exit "$rc"
