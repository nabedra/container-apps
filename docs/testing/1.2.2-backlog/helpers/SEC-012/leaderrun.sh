#!/usr/bin/env bash
# SEC-012: make the current leader the bomb machine, then run full|mutant. Usage: leaderrun.sh full|mutant
# The cluster must be up with the outer caps, the jobs `jm` and `je` deployed (client.py prep) and the bomb image pushed (run.sh build-bomb).
# Precondition of a run: the bomb's machine is the leader right before the bomb starts. run.sh exits 6 ("NOT A RUN") when it is not;
# the move is then redone, at most 5 times. A try that exits 6 is not a run and leaves no data.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec012} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LIVE=$HOME/nca123/bin/live
for try in 1 2 3 4 5; do
    L=$("$LIVE" cli m2 cluster status | python3 -c 'import json,sys; print(json.load(sys.stdin)["leader_id"])')
    export MACHINE=m$((10#$L)) OTHER=m2 CM=m2
    [ "$MACHINE" = m2 ] && { OTHER=m1; CM=m1; }
    echo "try $try: leader $L, bomb machine $MACHINE, other $OTHER, client on $CM, load $(cut -d' ' -f1-3 /proc/loadavg)"
    bash "$HERE/run.sh" move || continue
    bash "$HERE/run.sh" "$1"; rc=$?
    [ $rc = 6 ] && { echo "try $try was not a run"; continue; }
    echo "MACHINE=$MACHINE"
    exit $rc
done
echo "no try had the bomb's machine as leader at the start"; exit 6
