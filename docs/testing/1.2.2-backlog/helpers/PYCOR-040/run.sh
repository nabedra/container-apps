#!/usr/bin/env bash
# PYCOR-040: usage.query returns exact integer rows. The scripted part on the SDK of this clone, the same part on a copy
# whose UsageRow parses counters through float (negative control), then the live part on a Docker cluster of 3
# controllers and 1 worker (about 12 minutes: the pod runs 3 minutes, then the numbers settle), then the cluster is removed.
# Usage: bash run.sh    (python3 = 3.14 for the scripted part, python3.11 for the live part; needs docker and ~/nca123/bin/live)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor040} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYCOR-040
PY=${PY:-python3.11}
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=~/nca123/bin/live
mkdir -p "$OUT/control"
cleanup() { "$LIVE" clean >/dev/null 2>&1; rm -rf "$WORK"; }
trap cleanup EXIT
{
  echo "commit $(git -C "$REPO" rev-parse HEAD)"; date -u; echo "uptime at the start:"; uptime
  "$PY" --version; python3 --version; openssl version; docker --version
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -c1-16)"
} >"$OUT/uptime.txt" 2>&1

if [ -z "${SKIP_SCRIPTED:-}" ]; then   # SKIP_SCRIPTED=1: the log of this part is already in $OUT
  echo "== product: scripted part"
  python3 "$HERE/scripted.py" --out "$OUT" >"$OUT/scripted.stdout" 2>&1
  echo "scripted exit $?" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/scripted.stdout"
  uptime >>"$OUT/uptime.txt"
fi

if [ -z "${SKIP_CONTROL:-}" ]; then   # SKIP_CONTROL=1: the control is already in $OUT/control
# negative control: a cp -rL copy outside the clone, patched; the clone is never touched
TMP=$(mktemp -d /tmp/nca-bl-pycor040.XXXXXX)
cp -rL "$REPO/sdk/python/src" "$TMP/src"
find "$TMP" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src/nabedra_container_apps"
diff -u "$REPO/sdk/python/src/nabedra_container_apps/status.py" "$TMP/src/nabedra_container_apps/status.py" >"$OUT/control/mutation.diff"
echo "== control: scripted part on the float copy"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/scripted.py" --out "$OUT/control" >"$OUT/control/scripted.stdout" 2>&1
echo "control scripted exit $? (must not be 0)" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/control/scripted.stdout"
uptime >>"$OUT/uptime.txt"
rm -rf "$TMP"
fi

echo "== cluster"
"$LIVE" prepare >"$OUT/../PYCOR-040.cluster.tmp" 2>&1 && "$LIVE" enroll >>"$OUT/../PYCOR-040.cluster.tmp" 2>&1 \
  || { echo "cluster did not come up"; tail -3 "$OUT/../PYCOR-040.cluster.tmp" | cut -c1-200; rm -f "$OUT/../PYCOR-040.cluster.tmp"; exit 2; }
rm -f "$OUT/../PYCOR-040.cluster.tmp"   # the enroll output can hold join tokens: never kept
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
uptime >>"$OUT/uptime.txt"
echo "== product: live part"
"$PY" "$HERE/live_check.py" --out "$OUT" >"$OUT/live.stdout" 2>&1
echo "live exit $?" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/live.stdout"
echo "uptime at the end:" >>"$OUT/uptime.txt"; uptime >>"$OUT/uptime.txt"
( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ) | tee -a "$OUT/uptime.txt"
