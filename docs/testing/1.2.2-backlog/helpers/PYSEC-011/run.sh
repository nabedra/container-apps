#!/usr/bin/env bash
# PYSEC-011: the check on the SDK of this clone, then on a patched copy that skips the timestamp check.
# Usage: bash run.sh   (from anywhere; python3 = 3.14; in-process, no network)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-011"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)" | tee "$OUT/run.log"
echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pysec011.XXXXXX)"
cp -r sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/webhook.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "    if abs(now_ms - int(timestamp)) > skew_ms:\n"
new = "    if False and abs(now_ms - int(timestamp)) > skew_ms:\n"
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the package that skips the timestamp check ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/webhook.py "$TMP/src/nabedra_container_apps/webhook.py" | tee -a "$OUT/control/run.log"
mkdir -p "$OUT/control/out"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control/out" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
