#!/usr/bin/env bash
# PYCOR-012: the check on the SDK of this clone, then twice on patched copies of the package (the negative controls).
#   control A  `webhooks.test` removed (the record's control removes `registries.test`; registries no longer exist on 1.2.2)
#   control B  five other mutations, one per kind of difference the check reports
# Usage: bash run.sh   (from anywhere; python3 = 3.14). Nothing in sdk/python/src is written: the copies are made with cp -rL.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-012"
mkdir -p "$OUT/control-a" "$OUT/control-b"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  uptime $(uptime)" | tee "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor012.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

echo "== control A: copy of the package without WebhookCollection.test ==" | tee "$OUT/control-a/run.log"
cp -rL sdk/python/src "$TMP/a"
find "$TMP/a" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/a/nabedra_container_apps/_webhooks.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
start = text.index("    def test(self, id: str) -> CheckResult:")
end = text.index("    def deliveries(", start)
open(path, "w", encoding="utf-8").write(text[:start] + text[end:])
PY
diff -u sdk/python/src/nabedra_container_apps/_webhooks.py "$TMP/a/nabedra_container_apps/_webhooks.py" | tee -a "$OUT/control-a/run.log"
NCA_SDK_SRC="$TMP/a" python3 "$HERE/check.py" --out "$OUT/control-a" 2>&1 | tee -a "$OUT/control-a/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control-a/run.log"

echo "== control B: copy of the package with five other mutations ==" | tee "$OUT/control-b/run.log"
cp -rL sdk/python/src "$TMP/b"
find "$TMP/b" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/b/nabedra_container_apps" <<'PY'
import sys
from pathlib import Path
root = Path(sys.argv[1])

def patch(name, old, new):
    path = root / name
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (name, old, text.count(old))
    path.write_text(text.replace(old, new), encoding="utf-8")

# 1. an extra public method on a collection (and a create on a declarative resource)
patch("_apps.py", "    def start(self, app_id: str) -> None:", "    def create(self, app_id: str) -> None:\n        return None\n\n    def start(self, app_id: str) -> None:")
# 2. a different default
patch("_machines.py", 'def drain(self, machine_id: str, *, timeout: Timeout | None = "10m")', 'def drain(self, machine_id: str, *, timeout: Timeout | None = "5m")')
# 3. a keyword-only marker removed
patch("_certificates.py", "def remove(self, id: str, *, force: bool = False)", "def remove(self, id: str, force: bool = False)")
# 4. a removed name present again
patch("_secrets.py", "    def remove(self, name: str) -> None:", "    def rotate(self, name: str, value: str) -> SecretInfo:\n        return self.set(name, value)\n\n    def remove(self, name: str) -> None:")
# 5. a result object that opens a socket
patch("_common.py", '        """Releases the connection; idempotent and safe from any thread."""', '        """Releases the connection; idempotent and safe from any thread."""\n        import socket\n        socket.getaddrinfo("localhost", 80)')
PY
diff -ru sdk/python/src/nabedra_container_apps "$TMP/b/nabedra_container_apps" -x __pycache__ | tee -a "$OUT/control-b/run.log"
NCA_SDK_SRC="$TMP/b" python3 "$HERE/check.py" --out "$OUT/control-b" 2>&1 | tee -a "$OUT/control-b/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control-b/run.log"

echo "== differences of each control against the real run (findings.tsv, subject and kind) ==" | tee "$OUT/control-diff.txt"
for c in control-a control-b; do
  echo "-- $c: findings that the real run does not have" | tee -a "$OUT/control-diff.txt"
  diff <(cut -f2,3 "$OUT/findings.tsv" | sort) <(cut -f2,3 "$OUT/$c/findings.tsv" | sort) | grep '^>' | tee -a "$OUT/control-diff.txt"
  echo "-- $c: findings of the real run that are gone" | tee -a "$OUT/control-diff.txt"
  diff <(cut -f2,3 "$OUT/findings.tsv" | sort) <(cut -f2,3 "$OUT/$c/findings.tsv" | sort) | grep '^<' | tee -a "$OUT/control-diff.txt"
done
echo "== git diff of the product tree after the controls (must be empty) ==" | tee -a "$OUT/control-diff.txt"
git diff --stat -- sdk daemon | tee -a "$OUT/control-diff.txt"
echo "(end)" | tee -a "$OUT/control-diff.txt"
