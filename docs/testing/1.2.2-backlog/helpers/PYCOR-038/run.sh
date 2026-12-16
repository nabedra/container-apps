#!/usr/bin/env bash
# PYCOR-038: a rejected batch commits nothing. The check on the SDK of this clone (local part on a scripted endpoint, then
# the live part on a Docker cluster of 3 controllers and 1 worker), then the same check on a copy of the SDK that sends each
# resource as its own request (negative control), then the cluster is removed.
# Usage: bash run.sh    (python3 = 3.14; about 25 minutes with the cluster; needs docker and ~/nca123/bin/live)
#   LIVE_PREFIX=nca-bl-pycor038 LIVE_SUBNET_PREFIX=172.31.249 LIVE_CLONE=t14 NCA_BIN=~/nca123/rel/nca-99c364ed
#   SKIP_UP=1 reuses a running cluster of the prefix; KEEP=1 leaves it up at the end.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor038} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t14}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYCOR-038
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=~/nca123/bin/live
mkdir -p "$OUT/control"
cleanup() { if [ -z "${KEEP:-}" ]; then "$LIVE" clean >/dev/null 2>&1; rm -rf "$WORK"; fi; }
trap cleanup EXIT
cd "$REPO"
{
  echo "commit $(git rev-parse HEAD)"; date -u; python3 --version; openssl version; docker --version
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "uptime at the start:"; uptime
} >"$OUT/uptime.txt" 2>&1

if [ "${SKIP_UP:-0}" != 1 ]; then
  "$LIVE" prepare >"$OUT/../PYCOR-038.cluster.tmp" 2>&1 && "$LIVE" enroll >>"$OUT/../PYCOR-038.cluster.tmp" 2>&1 \
    || { echo "cluster did not come up"; tail -3 "$OUT/../PYCOR-038.cluster.tmp" | cut -c1-200; rm -f "$OUT/../PYCOR-038.cluster.tmp"; exit 2; }
  rm -f "$OUT/../PYCOR-038.cluster.tmp"   # the enroll output can hold join tokens: never kept
fi
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
uptime >>"$OUT/uptime.txt"

echo "== product: the check on the SDK of this clone"
python3 "$HERE/check.py" --out "$OUT" >"$OUT/check.stdout" 2>&1
echo "check exit $?" | tee -a "$OUT/uptime.txt"; tail -2 "$OUT/check.stdout"
echo "uptime after the check:" >>"$OUT/uptime.txt"; uptime >>"$OUT/uptime.txt"

# negative control: a cp -rL copy outside the clone, patched; the clone is never touched
TMP=$(mktemp -d /tmp/nca-bl-pycor038.XXXXXX)
cp -rL "$REPO/sdk/python/src" "$TMP/src"
find "$TMP" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src/nabedra_container_apps"
diff -u "$REPO/sdk/python/src/nabedra_container_apps/cluster.py" "$TMP/src/nabedra_container_apps/cluster.py" >"$OUT/control/mutation.diff"
echo "== control: the same check on the copy that sends each resource as its own request"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" >"$OUT/control/check.stdout" 2>&1
echo "control exit $? (must not be 0)" | tee -a "$OUT/uptime.txt"; tail -2 "$OUT/control/check.stdout"
echo "uptime after the control:" >>"$OUT/uptime.txt"; uptime >>"$OUT/uptime.txt"
rm -rf "$TMP"
( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ) | tee -a "$OUT/uptime.txt"
