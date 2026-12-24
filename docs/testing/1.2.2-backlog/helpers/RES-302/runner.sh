#!/usr/bin/env bash
# RES-302 on a GitHub runner: the cluster, the zone step, the given seeds, the journals and the reports.
#   runner.sh OUT_DIR FIRST-LAST      env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
# The cluster is left up, so that the workflow can collect the machines' journals.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=${1:?usage: runner.sh OUT_DIR FIRST-LAST}
PART=${2:?usage: runner.sh OUT_DIR FIRST-LAST}
export PYTHONDONTWRITEBYTECODE=1
bash "$HERE/run.sh" "$OUT" up || exit 2
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q 'wg could not configure'; then
    echo "runner without WireGuard" >"$OUT/wg.txt"
    exit 97
fi
rc=0
bash "$HERE/run.sh" "$OUT" timed zones || rc=1
bash "$HERE/run.sh" "$OUT" timed seeds "$PART" || rc=1
bash "$HERE/run.sh" "$OUT" journals
python3 "$HERE/leaders.py" "$OUT" | tee "$OUT/leaders-report.txt" || rc=1
python3 "$HERE/summarise.py" "$OUT" | tee "$OUT/summary.txt" || rc=1
exit $rc
