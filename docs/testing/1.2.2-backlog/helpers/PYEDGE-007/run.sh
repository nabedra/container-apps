#!/usr/bin/env bash
# PYEDGE-007, scripted part. Usage: bash run.sh [real|old|latin1]   (default: all three; python3 = 3.14)
#   real    the package of this clone
#   old     the tree before PR #162 (commit f3f125b5), exported with git archive into a temporary directory
#   latin1  negative control: a cp -rL copy of the package whose request body is encoded as Latin-1 (replace)
# The live part is run_live.sh. Needs assets/PYEDGE-007/live-answers.json from probe.py (the daemon's own answers).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-007"
mkdir -p "$OUT"
cd "$REPO"
WHAT="${1:-all}"
tree_hash() { (cd "$1" && find nabedra_container_apps -name '*.py' | sort | xargs sha256sum | sha256sum | cut -c1-64); }

if [ "$WHAT" = all ] || [ "$WHAT" = real ]; then
  {
    echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  uptime $(uptime)"
    echo "package tree sha256 (sha256 of the sorted per-file sha256 list): $(tree_hash sdk/python/src)"
    python3 "$HERE/check.py" --out "$OUT"
    echo "exit code $?"
  } 2>&1 | tee "$OUT/run-real.log"
fi

if [ "$WHAT" = all ] || [ "$WHAT" = old ]; then
  TMP="$(mktemp -d /tmp/nca-bl-pyedge007-old.XXXXXX)"
  git archive f3f125b5 sdk/python | tar -x -C "$TMP"
  {
    echo "tree before PR #162: commit f3f125b5, exported to $TMP"
    echo "package tree sha256: $(tree_hash "$TMP/sdk/python/src")"
    NCA_SDK_SRC="$TMP/sdk/python/src" python3 "$HERE/check.py"
    echo "exit code $?"
  } 2>&1 | tee "$OUT/run-old-tree.log"
  rm -rf "$TMP"
fi

if [ "$WHAT" = all ] || [ "$WHAT" = latin1 ]; then
  TMP="$(mktemp -d /tmp/nca-bl-pyedge007-latin1.XXXXXX)"
  cp -rL sdk/python/src "$TMP/src"
  find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
  python3 - "$TMP/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = 'allow_nan=False).encode("utf-8")'
new = 'allow_nan=False).encode("latin-1", "replace")'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
  {
    echo "negative control: the request body is encoded as Latin-1 with replacement"
    diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tail -n +3
    echo "package tree sha256: $(tree_hash "$TMP/src")"
    NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py"
    echo "exit code $?"
  } 2>&1 | tee "$OUT/run-latin1-control.log"
  rm -rf "$TMP"
fi
echo "git diff of the clone (must be empty for product files):"
git diff --stat -- sdk daemon | tail -n 3
