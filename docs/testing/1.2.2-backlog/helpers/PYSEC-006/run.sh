#!/usr/bin/env bash
# PYSEC-006 (second attempt: output under evidence/assets/PYSEC-006/rerun), scripted part, threads part and the negative control. Usage: bash run.sh   (python3 = 3.14; about 3 minutes)
# 1. the check on the SDK of this clone (parts proof, static, scripted)  -> evidence/assets/PYSEC-006/scripted
# 2. the same check on a copy whose transport keeps the last request body -> evidence/assets/PYSEC-006/control/scripted
# Expected before the run: 1 exits 0 or 1 with the sentences named in expectations.md; 2 exits 1 and Q5 and Q6 fail on it.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-006/rerun"
mkdir -p "$OUT/scripted" "$OUT/control/scripted" "$OUT/threads"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  uptime $(uptime)"
python3 "$HERE/check.py" --part proof,static,scripted --out "$OUT/scripted" --tag "real SDK" > /dev/null
echo "check on this clone: exit $?"
python3 "$HERE/check.py" --part proof,threads --out "$OUT/threads" --tag "real SDK, threads" > /dev/null
echo "threads part: exit $?"
TMP="$(mktemp -d /tmp/nca-bl-pysec006.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" > "$OUT/control/mutant.diff"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --part proof,static,scripted --out "$OUT/control/scripted" --tag "control: transport keeps the last request body" > /dev/null
echo "control: exit $? (must not be 0)"
rm -rf "$TMP"
echo "uptime $(uptime)"
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
