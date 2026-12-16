#!/usr/bin/env bash
# PYCOR-017: the scripted part and the live part on the SDK of this clone, then both on a copy of the SDK that fills
# `allocatable` from `capacity` (the negative control).
# Usage: bash run.sh      (python3 = 3.14; needs ~/nca123/bin/live and Docker; about 15 minutes)
#   LIVE_PREFIX=nca-bl-pycor017 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t4 NCA_BIN=~/nca123/rel/nca-99c364ed
#   SKIP_UP=1 reuses a running cluster of the prefix; KEEP=1 leaves it up.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-017"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t4}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
mkdir -p "$OUT/control"
cd "$REPO"
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  curl $(curl --version | head -1 | cut -d' ' -f1-2)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
  echo "uptime $(uptime)"
} | tee "$OUT/run.log"

echo "== scripted part on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/scripted.py" --out "$OUT" > "$OUT/scripted.log" 2>&1
echo "scripted exit code $?  $(tail -2 "$OUT/scripted.log" | tr '\n' ' ')" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

echo "== live part on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/live.py" --out "$OUT/live" > "$OUT/live.log" 2>&1
echo "live exit code $?  $(tail -3 "$OUT/live.log" | tr '\n' ' ')" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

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
echo "== negative control: a copy of the SDK that fills allocatable from capacity ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/status.py "$TMP/src/nabedra_container_apps/status.py" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/scripted.py" --out "$OUT/control" > "$OUT/control/scripted.log" 2>&1
echo "scripted exit code $? (must not be 0)  $(tail -2 "$OUT/control/scripted.log" | tr '\n' ' ')" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/live.py" --reuse --out "$OUT/control/live" > "$OUT/control/live.log" 2>&1
echo "live exit code $? (must not be 0)  $(tail -3 "$OUT/control/live.log" | tr '\n' ' ')" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    echo "cluster removed; containers left with the prefix: $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/run.log"
fi
