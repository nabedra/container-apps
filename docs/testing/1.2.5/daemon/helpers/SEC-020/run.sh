#!/usr/bin/env bash
# SEC-020 on 1.2.5: a fresh fixture of 3 bare machines, run.py, teardown.
#   bash run.sh product|control BINARY [OUT_DIR]
set -uo pipefail
mode=$1
binary=$2
H=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$(cd "$H/../shared" && pwd)
out=${3:-$H/../../evidence/recheck/assets/SEC-020/$mode}
export FIX_PREFIX=${FIX_PREFIX:-nca-o8} FIX_SUBNET=${FIX_SUBNET:-172.31.169} PYTHONDONTWRITEBYTECODE=1
mkdir -p "$out"

~/nca127/bin/quiet wait
waited=0
while [ "$(~/nca127/bin/clusters)" -ge 9 ] && [ "$waited" -lt 30 ]; do
    sleep 60
    waited=$((waited + 1))
done
echo "clusters before: $(~/nca127/bin/clusters) (waited $waited min); $(uptime)"

trap 'bash "$S/cluster.sh" down' EXIT
bash "$S/cluster.sh" machines 3 --binary "$binary" || exit 3
eval "$(bash "$S/cluster.sh" env)"
python3 "$H/run.py" "$out" "$mode"
rc=$?
echo "run.py exit $rc; $(uptime)"
exit $rc
