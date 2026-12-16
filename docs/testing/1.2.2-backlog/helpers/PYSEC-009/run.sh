#!/usr/bin/env bash
# PYSEC-009, scripted part: the check on the SDK of this clone, then the same check on a copy of the package that
# skips the comparison of the cluster id (both places: the X-NCA-Cluster-Id header of the first answer and the
# cluster_id of the /v3/info answer).
# Expected before the run: the real package exits 0; the control exits 1, S1 and S5 still pass on it, and the
# mismatch parts S2, S3 and the two error variants of S4 fail (no error raised, more than 1 request in the log).
# Usage: bash run.sh   (python3 = 3.14; about a minute)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-009${SUB:+/$SUB}"; PARTS=${PARTS:-S1,S2,S3,S4,S5}   # PARTS=S3 SUB=rerun-s3: the one rerun
mkdir -p "$OUT/control"
cd "$REPO"
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --parts "$PARTS" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pysec009.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
for old, new in (
    ("        if reported is not None and reported != self._key.cluster_id:\n", "        if False:  # mutant: no comparison\n"),
    ("            if cluster_id != self._key.cluster_id:\n", "            if False:  # mutant: no comparison\n"),
):
    assert text.count(old) == 1, (old, text.count(old))
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
PY
echo "== negative control: a copy of the package that never compares the cluster id ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --parts "$PARTS" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
