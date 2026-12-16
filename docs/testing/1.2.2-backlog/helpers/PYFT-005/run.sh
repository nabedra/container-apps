#!/usr/bin/env bash
# PYFT-005, scripted part: the check on the SDK of this clone, and at the same time the same check on a copy
# of the package that reuses a dead connection and does not reconnect (two lines patched).
# Usage: bash run.sh   (from anywhere; python3 = 3.14; about 10 minutes, the pauses between calls are real time)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-005"
MUT="${MUT:-$HOME/nca123/rel/mut-PYFT-005}"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
echo "uptime at start: $(uptime)" | tee -a "$OUT/run.log"
(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1) \
    | sed 's/^/sdk tree sha256 (list of file sha256s): /' | tee -a "$OUT/run.log"

# the mutant: a copy (cp -rL, never a link), two patched lines
rm -rf "$MUT"; mkdir -p "$MUT"
cp -rL sdk/python/src "$MUT/src"
find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$MUT/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
for old, new in (
    ("            if conn.stale():\n                conn.close()\n                continue\n",
     "            if False:  # mutant: a dead connection is taken as it is\n                conn.close()\n                continue\n"),
    ("MAX_ATTEMPTS = 5\n", "MAX_ATTEMPTS = 1  # mutant: no second attempt on a new connection\n"),
):
    assert text.count(old) == 1, old
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
PY
{
    echo "== negative control: copy of the package, a dead pooled connection is taken, one attempt only =="
    diff -u sdk/python/src/nabedra_container_apps/_transport.py "$MUT/src/nabedra_container_apps/_transport.py"
    echo "mutant tree sha256 (list of file sha256s): $(cd "$MUT/src/nabedra_container_apps" && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
} | tee "$OUT/control/run.log"

echo "== check on the SDK of this clone, and the control, at the same time ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" >"$OUT/check.stdout" 2>&1 &
PID1=$!
NCA_SDK_SRC="$MUT/src" python3 "$HERE/check.py" --out "$OUT/control" >"$OUT/control/check.stdout" 2>&1 &
PID2=$!
wait $PID1; RC1=$?
wait $PID2; RC2=$?
cat "$OUT/check.stdout" | tee -a "$OUT/run.log"
echo "exit code $RC1" | tee -a "$OUT/run.log"
cat "$OUT/control/check.stdout" >>"$OUT/control/run.log"
echo "exit code $RC2 (must not be 0)" | tee -a "$OUT/control/run.log"
rm -f "$OUT/check.stdout" "$OUT/control/check.stdout" "$OUT/control/requests.jsonl.gz"
echo "uptime at end: $(uptime)" | tee -a "$OUT/run.log"
rm -rf "$MUT"
echo "== git status of the product tree (must print nothing) ==" | tee -a "$OUT/run.log"
git status --short sdk daemon | tee -a "$OUT/run.log"
