#!/usr/bin/env bash
# PYEDGE-008, scripted part: check.py on the SDK of this clone, then on a copy that stops at the first empty page (the control).
# Usage: bash run.sh        (python3 = 3.14; a few minutes; touches nothing outside the asset folder and one temporary copy)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-008"
mkdir -p "$OUT/scripted" "$OUT/control"
cd "$REPO"

{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | LC_ALL=C sort | xargs -I{} sh -c 'echo {}; cat {}' | sha256sum | cut -d' ' -f1)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/scripted/run.log"
python3 -I -B "$HERE/check.py" --out "$OUT/scripted" 2>&1 | tee -a "$OUT/scripted/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/scripted/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/scripted/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pyedge008.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 -I - "$TMP/src/nabedra_container_apps" <<'PY'
import sys
root = sys.argv[1]
def patch(name, old, new):
    path = f"{root}/{name}"
    text = open(path, encoding="utf-8").read()
    assert text.count(old) == 1, (name, text.count(old))
    open(path, "w", encoding="utf-8").write(text.replace(old, new))
# every list but usage.costs: Transport.iter_pages stops at the first empty page
patch("_transport.py",
      '                raise _malformed_answer(f"the list answer of {path} is malformed: items is missing or not a list", path="items")\n',
      '                raise _malformed_answer(f"the list answer of {path} is malformed: items is missing or not a list", path="items")\n'
      '            if not items:  # mutant: an empty page is the end\n                return\n')
patch("_usage.py",
      '                raise malformed("cost list", "items is missing or not a list", "items")\n',
      '                raise malformed("cost list", "items is missing or not a list", "items")\n'
      '            if not items:  # mutant: an empty page is the end\n                return rows\n')
PY
echo "== negative control: a copy of the package that stops at the first empty page ==" | tee "$OUT/control/run.log"
diff -ru -x __pycache__ sdk/python/src/nabedra_container_apps "$TMP/src/nabedra_container_apps" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 -I -B "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
