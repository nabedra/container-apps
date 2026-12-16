#!/usr/bin/env bash
# PYEDGE-004: the scripted table on the SDK of this clone, the same check on a copy without the local id checks
# (the negative control), then the live part on a cluster of 3 controllers and a worker, then the cluster is removed.
# Usage: bash run.sh      (python3 = 3.14 for the scripted part, python3.11 for the live part; docker and
#                          ~/nca123/bin/live; the cluster part takes about 5 minutes)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyedge004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t11}
export NCA_BIN=${NCA_BIN:-/home/dev/nca123/rel/nca-99c364ed}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYEDGE-004
RAW=$REPO/.run/pyedge004-raw
PY=${PY:-python3.11}
LIVE=~/nca123/bin/live
mkdir -p "$OUT/control" "$RAW"
{
  echo "commit $(git -C "$REPO" rev-parse HEAD)"; date -u; echo "uptime at the start:$(uptime)"
  python3 --version; "$PY" --version; openssl version; docker --version
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -c1-16)"
} >"$OUT/environment.txt" 2>&1

echo "== product: scripted part"
python3 "$HERE/check.py" --out "$OUT" >"$OUT/stdout.log" 2>&1
echo "scripted exit $?" | tee -a "$OUT/environment.txt"; tail -1 "$OUT/stdout.log"

# negative control: a cp -rL copy of the SDK outside the clone, patched; the clone is never touched
WORK=$(mktemp -d /tmp/nca-bl-pyedge004.XXXXXX)
cp -rL "$REPO/sdk/python/src" "$WORK/src"
find "$WORK" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$WORK/src/nabedra_container_apps"
diff -ru "$REPO/sdk/python/src" "$WORK/src" >"$OUT/control/mutation.diff"
echo "== control: scripted part on the mutant"
NCA_SDK_SRC="$WORK/src" python3 "$HERE/check.py" --out "$OUT/control" >"$OUT/control/stdout.log" 2>&1
echo "control exit $? (must not be 0)" | tee -a "$OUT/environment.txt"; tail -1 "$OUT/control/stdout.log"
rm -rf "$WORK"

cleanup() { "$LIVE" clean >>"$RAW/clean.log" 2>&1; }
trap cleanup EXIT
echo "== live part"
{ "$LIVE" prepare && "$LIVE" enroll; } >"$RAW/cluster-up.log" 2>&1 || { echo "cluster did not come up"; tail -5 "$RAW/cluster-up.log"; exit 2; }
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
"$LIVE" cli m1 version 2>&1 | head -3 >"$OUT/cluster-version.txt"
"$PY" "$HERE/live_check.py" --out "$OUT" >"$OUT/live.stdout" 2>&1
echo "live exit $?" | tee -a "$OUT/environment.txt"; tail -1 "$OUT/live.stdout"
{ echo "uptime at the end:$(uptime)"; ( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ); } | tee -a "$OUT/environment.txt"
