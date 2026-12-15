#!/usr/bin/env bash
# PYFT-010: the check on the SDK of this clone, then the same check on a patched copy that catches
# cursor_expired on reconnect and restarts from the newest event.
# Usage: bash run.sh   (from anywhere; python3 = 3.14). The recording is evidence/assets/PYFT-010/daemon-recording.json.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-010"
REC="$OUT/daemon-recording.json"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --recording "$REC" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

echo "== negative control: copy of the package that restarts from the newest event on cursor_expired ==" | tee "$OUT/control/run.log"
TMP="$(mktemp -d /tmp/nca-bl-pyft010.XXXXXX)"
cp -r sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/events.py" <<'EOF'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "            except ContainerAppsError as error:\n                # Only a failure"
new = ("            except ContainerAppsError as error:\n"
       "                if error.code == \"cursor_expired\":\n"
       "                    self._last = None  # catch it and start again from the newest event\n"
       "                    continue\n"
       "                # Only a failure")
assert text.count(old) == 1, "patch point not found"
open(path, "w", encoding="utf-8").write(text.replace(old, new))
EOF
diff -u sdk/python/src/nabedra_container_apps/events.py "$TMP/src/nabedra_container_apps/events.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --recording "$REC" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
