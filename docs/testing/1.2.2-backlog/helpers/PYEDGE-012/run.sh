#!/usr/bin/env bash
# PYEDGE-012: the check on the SDK of this clone, then the same check on a patched copy that keeps
# only a fixed list of event types (a watch skips others, webhook.verify refuses them).
# Usage: bash run.sh   (from anywhere; python3 = 3.14)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-012"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  $(uptime)" | tee "$OUT/run.log"
echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}  $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pyedge012.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps" <<'PY'
import sys
root = sys.argv[1]
KNOWN = '("app.created", "app.ready", "app.degraded", "app.stopped", "pod.started", "pod.ready", "machine.ready", "route.ready", "run.succeeded")'
path = root + "/events.py"
text = open(path, encoding="utf-8").read()
old = '                if not isinstance(value, dict) or "id" not in value:\n                    continue  # not an event line\n'
new = old + f'                if value.get("type") not in {KNOWN}:\n                    continue  # fixed list of types\n'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
path = root + "/webhook.py"
text = open(path, encoding="utf-8").read()
old = "    return Event._from_wire(data, path=\"body\")"
new = (f"    if isinstance(data, dict) and data.get(\"type\") not in {KNOWN}:\n"
       "        raise ValidationError(\"unknown event type\", path=\"body.type\")\n" + old)
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the package that keeps a fixed list of types ==" | tee "$OUT/control/run.log"
diff -ru sdk/python/src/nabedra_container_apps "$TMP/src/nabedra_container_apps" -x __pycache__ | tee -a "$OUT/control/run.log"
mkdir -p "$OUT/control/out"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control/out" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)  $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
echo "git diff of the product trees after the control:" | tee -a "$OUT/control/run.log"
git diff --stat -- sdk/python/src daemon/src | tee -a "$OUT/control/run.log"
