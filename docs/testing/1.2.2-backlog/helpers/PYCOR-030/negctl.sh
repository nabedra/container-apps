#!/usr/bin/env bash
# PYCOR-030 negative control: a copy of the SDK whose money parsing goes through float; scripted.py must fail on it.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-030"
mkdir -p "$OUT"
TMP="$(mktemp -d /tmp/nca-bl-pycor030.XXXXXX)"
cp -rL "$REPO/sdk/python/src" "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/status.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "            amount = Decimal(value)\n"
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, "            amount = Decimal(str(float(value)))  # mutant: through float\n"))
PY
{
  echo "== negative control: money() parses through float =="
  diff -u "$REPO/sdk/python/src/nabedra_container_apps/status.py" "$TMP/src/nabedra_container_apps/status.py"
  echo "uptime $(uptime)"
  PYCOR030_DETAIL=1 NCA_SDK_SRC="$TMP/src" python3 "$HERE/scripted.py"
  echo "exit code $? (must not be 0)"
} 2>&1 | tee "$OUT/scripted-control.log"
rm -rf "$TMP"
( cd "$REPO" && git status --short sdk daemon | tee -a "$OUT/scripted-control.log" )
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/scripted-control.log"
