#!/usr/bin/env bash
# PYFT-011, offline part: the check on the product (252 sequence cases, then the method cases), then the sequence
# cases on a copy of the SDK that raises the last error seen.
# Usage: bash run.sh        (about 3 minutes for the check, about 3 for the control; no cluster, no sudo)
#
# Expectation for the control, fixed before it ran: of the 252 sequence cases, exactly 54 fail: the sequences whose
# last (repeated) outcome is `unavailable` and that contain another outcome before it (3 two-outcome and 15
# three-outcome sequences = 18 per call, times 3 calls). All other 198 pass.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYFT-011
mkdir -p "$OUT" "$OUT/control"
PY=${PY:-python3}
{ date -u; uptime; "$PY" --version; openssl version; } >"$OUT/uptime.txt" 2>&1

"$PY" "$HERE/check.py" --out "$OUT" >"$OUT/run.log" 2>&1
echo "product exit $?" | tee -a "$OUT/uptime.txt"
tail -6 "$OUT/run.log"

# negative control: a cp -rL copy, patched; the clone is never touched
WORK=$(mktemp -d)
cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$WORK/nabedra_container_apps"
find "$WORK" -name __pycache__ -prune -exec rm -rf {} +
"$PY" "$HERE/mutate.py" "$WORK/nabedra_container_apps"
diff -ru "$REPO/sdk/python/src/nabedra_container_apps" "$WORK/nabedra_container_apps" -x __pycache__ >"$OUT/control/mutation.diff"
uptime >>"$OUT/uptime.txt"
"$PY" "$HERE/check.py" --sdk "$WORK" --only sequences --out "$OUT/control" >"$OUT/control/run.log" 2>&1
echo "control exit $?" | tee -a "$OUT/uptime.txt"
tail -4 "$OUT/control/run.log"
awk -F'\t' 'NR>1 && $14==0' "$OUT/control/cases.tsv" | wc -l | sed 's/^/control cases failed: /' | tee -a "$OUT/uptime.txt"
rm -rf "$WORK"
uptime >>"$OUT/uptime.txt"
( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines; status: $(git status --short sdk daemon aws-handler | wc -l) entries" ) | tee -a "$OUT/uptime.txt"
