#!/usr/bin/env bash
# PYEDGE-010: the check on the SDK of this clone against the recordings from the live cluster, then the same check
# on five patched copies of the package (negative controls). The recordings are made by live.sh (needs a cluster);
# this script needs none: it replays them through the scripted endpoint of shared/endpoint.py.
# Usage: bash run.sh   (from anywhere; python3 = 3.14; about 1 minute for the five runs)
# Exit codes of check.py: the number of failing sections. The product passes all four (the first run failed SHAPE and DECL,
# see the evidence note); each control must fail the section that its patch breaks.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-010"
REC="$OUT/recordings"
cd "$REPO"
mkdir -p "$OUT/control"
TREE=$(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)
{
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
echo "package tree sha256 (sha256 of the sorted per-file sha256sum list of sdk/python/src/nabedra_container_apps/*.py): $TREE"
echo "load $(cut -d' ' -f1-3 /proc/loadavg) at start"
echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --rec "$REC" --out "$OUT/tables" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
gzip -f "$OUT/tables/shape.tsv"

for MODE in strict states coerce keyerror lenient; do
    TMP="$(mktemp -d /tmp/nca-bl-pyedge010.XXXXXX)"
    cp -rL sdk/python/src "$TMP/src"
    find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 "$HERE/make_control.py" "$MODE" "$TMP/src/nabedra_container_apps"
    {
    echo "== negative control '$MODE': a copy of the package, patched (diff below) =="
    diff -u sdk/python/src/nabedra_container_apps/status.py "$TMP/src/nabedra_container_apps/status.py"
    diff -u sdk/python/src/nabedra_container_apps/specs.py "$TMP/src/nabedra_container_apps/specs.py"
    echo "package tree sha256 of the copy: $(cd "$TMP/src/nabedra_container_apps" && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
    echo "load $(cut -d' ' -f1-3 /proc/loadavg) at start"
    } > "$OUT/control/$MODE.log"
    NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --rec "$REC" 2>&1 | tee -a "$OUT/control/$MODE.log" | grep -E "^(sections|-- )"
    echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/control/$MODE.log"
    rm -rf "$TMP"
done
{
git status --short sdk daemon
echo "git diff of sdk/ and daemon/ (must be empty): $(git diff --stat -- sdk daemon | wc -l) lines"
} | tee -a "$OUT/control/diff-check.log"
