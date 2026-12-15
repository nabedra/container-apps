#!/usr/bin/env bash
# PYEDGE-014: the check on the SDK of this clone, then on two patched copies (a build that connects
# in Cluster.__init__, and a build whose __exit__ swallows the exception).
# Usage: bash run.sh   (from anywhere; python3 = 3.14, strict X.509 verification)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-014"
mkdir -p "$OUT/control" "$OUT/control-exit"
cd "$REPO"
ONLY="${1:-all}"   # "all", or "exit" to run only the second control
if [ "$ONLY" = all ]; then
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
fi

mutant() {  # description, output dir, which patch
  local TMP; TMP="$(mktemp -d /tmp/nca-bl-pyedge014.XXXXXX)"
  cp -r sdk/python/src "$TMP/src"
  find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
  python3 - "$TMP/src/nabedra_container_apps/cluster.py" "$3" <<'PY'
import sys
path, which = sys.argv[1:]
text = open(path, encoding="utf-8").read()
if which == "connect":
    old = "        self._transport = Transport(endpoint, key, seconds)\n"
    new = old + ("        import socket as _s\n        try:\n"
                 "            _s.create_connection((self._transport._endpoint.host, self._transport._endpoint.port), timeout=0.2).close()\n"
                 "        except OSError:\n            pass\n")
else:
    old = "        self.close()\n\n    def __repr__"
    new = "        self.close()\n        return True\n\n    def __repr__"
assert text.count(old) == 1, (which, text.count(old))
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
  echo "== negative control: $1 ==" | tee "$2/run.log"
  diff -u sdk/python/src/nabedra_container_apps/cluster.py "$TMP/src/nabedra_container_apps/cluster.py" | tee -a "$2/run.log"
  NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$2" 2>&1 | tee -a "$2/run.log"
  echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$2/run.log"
  rm -rf "$TMP"
}
[ "$ONLY" = all ] && mutant "a copy of the package that connects in Cluster.__init__" "$OUT/control" connect
mutant "a copy of the package whose __exit__ returns True" "$OUT/control-exit" exit
