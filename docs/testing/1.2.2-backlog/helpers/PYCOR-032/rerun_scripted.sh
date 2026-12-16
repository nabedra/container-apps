#!/usr/bin/env bash
# PYCOR-032: reruns only the scripted part, on the SDK of this clone and on the never-confirm copy. Used once, after the
# first scripted answer for an invite carried expires_at as an ISO string (the SDK reads integer milliseconds): a fault
# of the check, not of the SDK. No cluster needed.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-032/scripted-rerun"
mkdir -p "$OUT/control"
cd "$REPO"
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "uptime $(uptime)"
  echo "== scripted part on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --parts scripted --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"
TMP="$(mktemp -d /tmp/nca-bl-pycor032.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_tokens.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '    transport.request("POST", f"/v3/tokens/{seg(token.id)}:confirm", {}, write="repeatable", redact=secrets)\n'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, "    pass  # mutant: the confirm is never sent\n"))
PY
echo "== scripted part on the never-confirm copy ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_tokens.py "$TMP/src/nabedra_container_apps/_tokens.py" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --parts scripted --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
