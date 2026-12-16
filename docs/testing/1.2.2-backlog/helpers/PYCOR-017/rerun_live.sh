#!/usr/bin/env bash
# PYCOR-017: reruns only the live part, on the SDK of this clone and on the allocatable-from-capacity copy, on the running
# cluster of the first run (see "Correction after the first live run" in expectations.md). Used once.
# Usage: bash rerun_live.sh   (LIVE_PREFIX=nca-bl-pycor017 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t4; KEEP=1 leaves the cluster up)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-017"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t4}
cd "$REPO"
mkdir -p "$OUT/control"
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
  echo "uptime $(uptime)"
  echo "== live part, rerun, on the SDK of this clone =="
} | tee "$OUT/rerun-run.log"
python3 "$HERE/live.py" --reuse --out "$OUT/live" > "$OUT/live.log" 2>&1
echo "live exit code $?  $(tail -3 "$OUT/live.log" | tr '\n' ' ')" | tee -a "$OUT/rerun-run.log"
echo "uptime $(uptime)" | tee -a "$OUT/rerun-run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor017.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/status.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = 'allocatable=Quantity._from_wire(wire.sub("allocatable"), path=wire.at("allocatable")),'
new = 'allocatable=Quantity._from_wire(wire.sub("capacity"), path=wire.at("allocatable")),'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== live part, rerun, on the allocatable-from-capacity copy ==" | tee -a "$OUT/rerun-run.log"
diff -u sdk/python/src/nabedra_container_apps/status.py "$TMP/src/nabedra_container_apps/status.py" | tee -a "$OUT/rerun-run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/live.py" --reuse --out "$OUT/control/live" > "$OUT/control/live.log" 2>&1
echo "control live exit code $? (must not be 0)  $(tail -3 "$OUT/control/live.log" | tr '\n' ' ')" | tee -a "$OUT/rerun-run.log"
echo "uptime $(uptime)" | tee -a "$OUT/rerun-run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/rerun-run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/rerun-run.log"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    echo "cluster removed; containers left with the prefix: $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/rerun-run.log"
fi
