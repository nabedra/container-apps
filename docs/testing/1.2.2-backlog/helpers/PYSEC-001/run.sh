#!/usr/bin/env bash
# PYSEC-001: the check on the SDK of this clone (7 variants, each in a process of its own; about 12 minutes:
# the plain-HTTP runs wait out the retry back-off of the SDK), then the baseline variant on a copy of the
# package whose TLS context does not check the host name.
# Usage: bash run.sh   (from anywhere; python3 = 3.14, python3.11 for one variant; needs sudo for tcpdump)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-001"
mkdir -p "$OUT/control"
cd "$REPO"
echo "== check on the SDK of this clone ==" | tee "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
rm -f "$OUT/check.log"

TMP="$(mktemp -d /tmp/nca-bl-pysec001-ctl.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_key.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "    ctx.check_hostname = True\n"
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, "    ctx.check_hostname = False\n"))
PY
echo "== negative control: a copy of the package whose TLS context does not check the host name ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_key.py "$TMP/src/nabedra_container_apps/_key.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --variants baseline --skip-plain --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -f "$OUT/control/certs.txt" "$OUT/control/source-scan.txt" "$OUT/control/plain.tsv" "$OUT/control/capture.txt" "$OUT/control/check.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
