#!/usr/bin/env bash
# PYFT-004: the check on the SDK of this clone, then the same check on a patched copy that also resends after a 409 conflict.
# Usage: bash run.sh   (from anywhere; python3 = 3.14; about 3 minutes per run because of the backoff between attempts)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-004"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pyft004.XXXXXX)"
cp -r sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "            raise wire_error\n\n        # The budget ran out"
new = ("            if status == 409:  # mutant: a conflict is retried like an unavailable answer\n"
       "                outcomes.append(\"unavailable\")\n"
       "                last_error = wire_error\n"
       "                last_detail = wire_error.message\n"
       "                continue\n"
       "            raise wire_error\n\n        # The budget ran out")
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the package that retries on 409 conflict ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
mkdir -p "$OUT/control/out"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control/out" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
