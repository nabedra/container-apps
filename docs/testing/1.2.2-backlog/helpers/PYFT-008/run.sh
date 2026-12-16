#!/usr/bin/env bash
# PYFT-008, scripted part: the check on the SDK of this clone, then the same check on a copy of the SDK in which a released
# stream keeps its connection (mutate.py).
# Expected before the run: the real package exits 0. The control exits 1: S1 and S2 (how a stream ends) still pass on it, S3 and S4 (the
# caller leaves, 0 sockets held) fail on every case that checks the sockets, and S2's extra "no socket held after the error" fails.
# Usage: bash run.sh   (WSL, python3 = 3.14, ss; about 2 minutes)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-008"
mkdir -p "$OUT/control"
cd "$REPO"
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  $(ss -V 2>&1 | head -1)"
  echo "sdk tree sha256 $(python3 "$HERE/tree_sha.py" sdk/python/src/nabedra_container_apps)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pyft008.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src"
echo "== negative control: a copy of the SDK whose released streams keep their connection ==" | tee "$OUT/control/run.log"
echo "mutant tree sha256 $(python3 "$HERE/tree_sha.py" "$TMP/src/nabedra_container_apps")" | tee -a "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
