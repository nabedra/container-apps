#!/usr/bin/env bash
# PYCOR-033: the check on the SDK of this clone, then the same check on a patched copy in which usage.query
# answers [] when the cluster answers unavailable.
# Usage: bash run.sh   (from anywhere; python3 = 3.14; about 3 minutes per run because of the backoff between attempts)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-033"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
echo "loadavg $(cat /proc/loadavg)" | tee -a "$OUT/run.log"
echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor033.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_usage.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '        items = self._transport.paginate("/v3/usage", query=query)\n'
new = ('        try:\n'
       '            items = self._transport.paginate("/v3/usage", query=query)\n'
       '        except UnavailableError:  # mutant: an unsupported feature answers an empty list\n'
       '            return []\n')
assert text.count(old) == 1, text.count(old)
text = text.replace(old, new).replace("from ._units import invalid\n", "from ._units import invalid\nfrom .errors import UnavailableError\n")
open(path, "w", encoding="utf-8").write(text)
PY
echo "== negative control: a copy of the package whose usage.query returns [] on unavailable ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_usage.py "$TMP/src/nabedra_container_apps/_usage.py" | tee -a "$OUT/control/run.log"
mkdir -p "$OUT/control/out"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control/out" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
echo "git status of sdk/python/src after the control: '$(git status --porcelain -- sdk/python/src)' (must be empty)" | tee -a "$OUT/control/run.log"
