#!/usr/bin/env bash
# PYEDGE-013: the check on the SDK of this clone, then the same check on a patched copy that accepts http://.
# Usage: bash run.sh   (from anywhere; python3 = 3.14, strict X.509 verification)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-013"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

echo "== negative control: copy of the package that accepts http:// ==" | tee "$OUT/control/run.log"
TMP="$(mktemp -d /tmp/nca-bl-pyedge013.XXXXXX)"
cp -r sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
sed -i '/plain HTTP is never allowed/s/raise _bad_endpoint(.*)/scheme = "https"/' "$TMP/src/nabedra_container_apps/_transport.py"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
