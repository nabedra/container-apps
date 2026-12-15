#!/usr/bin/env bash
# PYCOR-011: history and rollback per app. Brings up the fixture cluster, runs the check on the product, then the
# same check on a copy of the package whose rollback returns the requested revision, then removes the cluster.
# Usage: bash run.sh   (about 15 minutes; needs python3.11, openssl, docker and ~/nca123/bin/live)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor011} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t11}
export NCA_BIN=${NCA_BIN:-/home/dev/nca123/rel/nca-4d75c7d5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYCOR-011
PY=${PY:-python3.11}
mkdir -p "$OUT" "$OUT/control"
LIVE=~/nca123/bin/live
{ date -u; uptime; "$PY" --version; openssl version; docker --version; sha256sum "$NCA_BIN" | cut -c1-16; } >"$OUT/uptime.txt" 2>&1

"$LIVE" prepare >"$OUT/cluster-up.log" 2>&1 && "$LIVE" enroll >>"$OUT/cluster-up.log" 2>&1 || { echo "cluster did not come up"; tail -5 "$OUT/cluster-up.log"; exit 2; }
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
uptime >>"$OUT/uptime.txt"

"$PY" "$HERE/check.py" --out "$OUT" >"$OUT/stdout.log" 2>&1
echo "product exit $?" | tee -a "$OUT/uptime.txt"
tail -3 "$OUT/stdout.log"
uptime >>"$OUT/uptime.txt"

# negative control: a cp -rL copy of the package outside the clone; the clone is never touched
WORK=$(mktemp -d)
cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$WORK/nabedra_container_apps"
find "$WORK" -name __pycache__ -prune -exec rm -rf {} +
"$PY" "$HERE/mutate_rollback.py" "$WORK/nabedra_container_apps"
diff -ru "$REPO/sdk/python/src/nabedra_container_apps" "$WORK/nabedra_container_apps" -x __pycache__ >"$OUT/control/mutation.diff"
"$PY" "$HERE/check.py" --sdk "$WORK" --out "$OUT/control" >"$OUT/control/stdout.log" 2>&1
echo "control exit $?" | tee -a "$OUT/uptime.txt"
tail -8 "$OUT/control/stdout.log"
uptime >>"$OUT/uptime.txt"
rm -rf "$WORK"

"$LIVE" clean >>"$OUT/cluster-up.log" 2>&1
( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ) | tee -a "$OUT/uptime.txt"
