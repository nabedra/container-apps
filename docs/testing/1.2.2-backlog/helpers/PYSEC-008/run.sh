#!/usr/bin/env bash
# PYSEC-008: the check on the SDK of this clone (Linux), then the same check on a patched copy whose
# package __init__ starts a thread at module level (negative control).
# Usage: bash run.sh   (from anywhere; python3 = 3.14)
# macOS and Windows: the sdk-import suite of .github/workflows/ci.yml runs check.py there.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-008"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tail -n 4 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

echo "== negative control: copy of the package that starts a thread at module level ==" | tee "$OUT/control/run.log"
TMP="$(mktemp -d /tmp/nca-bl-pysec008.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
printf '\nimport threading as _t\n_t.Thread(target=_t.Event().wait, daemon=True).start()\n' >> "$TMP/src/nabedra_container_apps/__init__.py"
diff -u sdk/python/src/nabedra_container_apps/__init__.py "$TMP/src/nabedra_container_apps/__init__.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" --label linux > "$OUT/control/stdout.log" 2>&1
RC=$?
echo "FAIL lines: $(grep -c "^FAIL" "$OUT/control/stdout.log")" | tee -a "$OUT/control/run.log"
grep '^FAIL' "$OUT/control/stdout.log" | head -n 6 | cut -c1-260 | tee -a "$OUT/control/run.log"
tail -n 1 "$OUT/control/stdout.log" | tee -a "$OUT/control/run.log"
echo "exit code $RC (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"; rm -f "$OUT/control/stdout.log"
git -C "$REPO" diff --stat -- sdk daemon aws-handler | tee -a "$OUT/run.log"
