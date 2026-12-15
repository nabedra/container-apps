#!/usr/bin/env bash
# PYCOR-014: the check on the product, then the same check on a copy whose Pod re-fetches on attribute access.
# Usage: bash run.sh        (cluster up: live prepare && live enroll; set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE)
# Each run needs about 15 minutes. Needs python3.11 on the host (the Python of the client container) and openssl.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor014} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYCOR-014
mkdir -p "$OUT" "$OUT/control"
PY=${PY:-python3.11}
{ date -u; uptime; "$PY" --version; openssl version; } >"$OUT/uptime.txt" 2>&1

"$PY" "$HERE/check.py" --out "$OUT" >"$OUT/stdout.log" 2>&1
echo "product exit $?" | tee -a "$OUT/uptime.txt"
tail -1 "$OUT/stdout.log"

# negative control: a cp -rL copy, patched; the clone is never touched
WORK=$(mktemp -d)
cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$WORK/nabedra_container_apps"
find "$WORK" -name __pycache__ -prune -exec rm -rf {} +
"$PY" "$HERE/mutate_pod.py" "$WORK/nabedra_container_apps"
diff -ru "$REPO/sdk/python/src/nabedra_container_apps" "$WORK/nabedra_container_apps" -x __pycache__ >"$OUT/control/mutation.diff"
uptime >>"$OUT/uptime.txt"
"$PY" "$HERE/check.py" --sdk "$WORK" --out "$OUT/control" >"$OUT/control/stdout.log" 2>&1
echo "control exit $?" | tee -a "$OUT/uptime.txt"
tail -1 "$OUT/control/stdout.log"
rm -rf "$WORK"
( cd "$REPO" && git diff --stat -- sdk daemon aws-handler | tail -3; echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ) | tee -a "$OUT/uptime.txt"
