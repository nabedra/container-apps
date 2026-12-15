#!/usr/bin/env bash
# PYCOR-007: the check on the SDK of this clone, the zone diagnostic, then the same check on a patched copy
# whose labels parameter defaults to a shared {}.
# Usage: bash run.sh   (from anywhere; python3 = 3.14)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-007"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

echo "== diagnostic: which Job constructions open a file ==" | tee -a "$OUT/run.log"
python3 "$HERE/zone.py" 2>&1 | tee -a "$OUT/run.log"

echo "== negative control: copy of the package whose labels default to one shared {} ==" | tee "$OUT/control/run.log"
TMP="$(mktemp -d /tmp/nca-bl-pycor007.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/specs.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
for old, new, count in (
    ("labels: Mapping[str, str] | None = None,", "labels: Mapping[str, str] = {},", 3),  # _Workload, App, Job
    ('labels = _check_labels(labels, "labels")', '_check_labels(labels, "labels")', 1),  # validates, keeps the caller\'s object
    ("labels=MappingProxyType(labels)", "labels=labels", 1),
):
    assert text.count(old) == count, (old, text.count(old))
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
PY
diff -u sdk/python/src/nabedra_container_apps/specs.py "$TMP/src/nabedra_container_apps/specs.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
