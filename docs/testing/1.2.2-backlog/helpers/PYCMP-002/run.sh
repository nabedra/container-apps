#!/usr/bin/env bash
# PYCMP-002: the scripted part on the SDK of this clone, the same check on a copy whose errors.py maps `unavailable` to
# TransportError (the negative control), then the live part on a cluster of 3 controllers and a worker, for the product and for
# the copy. Usage: bash run.sh   (python3 = 3.14 for the scripted part, python3.11 for the live part; about 10 minutes)
#   LIVE_PREFIX=nca-bl-pycmp002 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t NCA_BIN=~/nca123/rel/nca-2b0f1eaa
#   SKIP_UP=1 uses a cluster that is already up (prepare and enroll); KEEP=1 leaves the cluster and the copy in place.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCMP-002"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycmp002} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2b0f1eaa}
MUT="$HOME/nca123/rel/mut-PYCMP-002"
RAW="$REPO/.run/PYCMP-002-raw"
LIVE=~/nca123/bin/live
mkdir -p "$OUT/control" "$RAW"
cd "$REPO"
cleanup() {
    # the stopped controllers are started again whatever happened
    docker exec "$LIVE_PREFIX-m1" systemctl start nca >/dev/null 2>&1
    docker exec "$LIVE_PREFIX-m4" systemctl start nca >/dev/null 2>&1
    if [ "${KEEP:-0}" != 1 ]; then
        "$LIVE" clean >>"$RAW/clean.log" 2>&1
        rm -rf "$MUT" "$HOME/nca123/live-$LIVE_PREFIX"
    fi
}
trap cleanup EXIT

{
    echo "commit $(git rev-parse HEAD)  python3 $(python3 --version 2>&1)  python3.11 $(python3.11 --version 2>&1)  $(openssl version)  $(curl --version | head -1 | cut -d' ' -f1-2)"
    echo "sdk tree sha256 $(python3 - <<'PY'
import hashlib, pathlib
pkg = pathlib.Path("sdk/python/src/nabedra_container_apps")
h = hashlib.sha256()
for p in sorted(pkg.rglob("*.py")):
    if "__pycache__" not in p.parts:
        h.update(str(p.relative_to(pkg)).encode() + b"\0" + p.read_bytes() + b"\0")
print(h.hexdigest())
PY
)"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -c1-16)"
    echo "uptime at the start: $(uptime)"
} | tee "$OUT/run.log"

echo "== scripted part on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" >"$RAW/scripted.out" 2>&1
echo "scripted exit code $?" | tee -a "$OUT/run.log"
tail -4 "$RAW/scripted.out" | tee -a "$OUT/run.log"

echo "== negative control: a copy of the SDK whose errors.py maps unavailable to TransportError ==" | tee "$OUT/control/run.log"
rm -rf "$MUT"
cp -rL sdk/python/src "$MUT"
find "$MUT" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$MUT/nabedra_container_apps/errors.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '    "unavailable": UnavailableError,\n'
new = '    "unavailable": TransportError,\n'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
diff -u sdk/python/src/nabedra_container_apps/errors.py "$MUT/nabedra_container_apps/errors.py" | tee "$OUT/control/mutation.diff" >>"$OUT/control/run.log"
NCA_SDK_SRC="$MUT" python3 "$HERE/check.py" --control --out "$OUT/control" >"$RAW/scripted-control.out" 2>&1
echo "scripted control exit code $? (must not be 0)" | tee -a "$OUT/control/run.log"
grep -E "^CONTROL|^  failing|^  expected|^(PASS|FAIL):" "$RAW/scripted-control.out" | tee -a "$OUT/control/run.log"

echo "== live cluster ==" | tee -a "$OUT/run.log"
if [ "${SKIP_UP:-0}" != 1 ]; then
    { "$LIVE" prepare && "$LIVE" enroll; } >"$RAW/cluster-up.log" 2>&1 || { echo "cluster did not come up"; tail -5 "$RAW/cluster-up.log"; exit 2; }
fi
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
"$LIVE" cli m1 version 2>&1 | head -3 >"$OUT/cluster-version.txt"
echo "live: product" | tee -a "$OUT/run.log"
python3.11 -u "$HERE/live_check.py" --out "$OUT" --name product >"$RAW/live.out" 2>&1
echo "live exit code $?" | tee -a "$OUT/run.log"
tail -6 "$RAW/live.out" | tee -a "$OUT/run.log"
docker exec "$LIVE_PREFIX-m1" systemctl start nca >/dev/null 2>&1
docker exec "$LIVE_PREFIX-m4" systemctl start nca >/dev/null 2>&1
echo "live: control" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$MUT" python3.11 -u "$HERE/live_check.py" --sdk "$MUT" --out "$OUT/control" --name control >"$RAW/live-control.out" 2>&1
echo "live control exit code $? (must not be 0)" | tee -a "$OUT/control/run.log"
tail -14 "$RAW/live-control.out" | tee -a "$OUT/control/run.log"
echo "uptime at the end: $(uptime)" | tee -a "$OUT/run.log"
echo "== git status of the product tree (must print nothing) ==" | tee -a "$OUT/run.log"
git status --short sdk daemon aws-handler | tee -a "$OUT/run.log"
