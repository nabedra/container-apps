#!/usr/bin/env bash
# PYCOR-016: the scripted part on the SDK of this clone, the same check on a copy whose apps.status caches for 5 s,
# then a live cluster (3 controllers and a worker) behind a counting proxy, the product and the copy.
# Usage: bash run.sh   (python3 = 3.14 for the scripted part, python3.11 for the live part; about 12 minutes plus the cluster)
#   LIVE_PREFIX=nca-bl-pycor016 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t12 NCA_BIN=~/nca123/rel/nca-99c364ed
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-016"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor016} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
MUT="$HOME/nca123/rel/mut-PYCOR-016"
RAW="$REPO/.run/PYCOR-016-raw"
LIVE=~/nca123/bin/live
mkdir -p "$OUT/control" "$RAW"
cd "$REPO"
cleanup() {
    "$LIVE" clean >>"$RAW/clean.log" 2>&1
    rm -rf "$MUT" "$HOME/nca123/live-$LIVE_PREFIX"
}
trap cleanup EXIT

{
    echo "commit $(git rev-parse HEAD)  python3 $(python3 --version 2>&1)  python3.11 $(python3.11 --version 2>&1)  openssl $(openssl version)"
    echo "sdk tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" sdk/python/src/nabedra_container_apps)"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -c1-16)"
    echo "uptime at the start: $(uptime)"
} | tee "$OUT/run.log"

echo "== scripted part on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" >"$RAW/scripted.out" 2>&1
echo "scripted exit code $?" | tee -a "$OUT/run.log"
tail -4 "$RAW/scripted.out" | tee -a "$OUT/run.log"

echo "== negative control: a copy of the SDK whose apps.status caches for 5 s ==" | tee "$OUT/control/run.log"
rm -rf "$MUT"
cp -rL sdk/python/src "$MUT"
find "$MUT" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$MUT/nabedra_container_apps/_apps.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '        return AppStatus._from_wire(self._transport.request("GET", _path(app_id, "/status")))\n'
new = (
    '        import time as _t\n'
    '        _cache = globals().setdefault("_MUTANT_CACHE", {})\n'
    '        _hit = _cache.get((id(self._transport), app_id))\n'
    '        if _hit is not None and _t.monotonic() - _hit[0] < 5.0:\n'
    '            return _hit[1]\n'
    '        _value = AppStatus._from_wire(self._transport.request("GET", _path(app_id, "/status")))\n'
    '        _cache[(id(self._transport), app_id)] = (_t.monotonic(), _value)\n'
    '        return _value\n'
)
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
diff -u sdk/python/src/nabedra_container_apps/_apps.py "$MUT/nabedra_container_apps/_apps.py" | tee "$OUT/control/mutation.diff" >>"$OUT/control/run.log"
echo "mutant tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" "$MUT/nabedra_container_apps")" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$MUT" python3 "$HERE/check.py" --out "$OUT/control" >"$RAW/scripted-control.out" 2>&1
echo "scripted control exit code $? (must not be 0)" | tee -a "$OUT/control/run.log"
tail -14 "$RAW/scripted-control.out" | tee -a "$OUT/control/run.log"

echo "== live cluster ==" | tee -a "$OUT/run.log"
{ "$LIVE" prepare && "$LIVE" enroll; } >"$RAW/cluster-up.log" 2>&1 || { echo "cluster did not come up"; tail -5 "$RAW/cluster-up.log"; exit 2; }
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
"$LIVE" cli m1 version 2>&1 | head -3 >"$OUT/cluster-version.txt"
echo "live: product" | tee -a "$OUT/run.log"
python3.11 "$HERE/live_check.py" --out "$OUT" --name product >"$RAW/live.out" 2>&1
echo "live exit code $?" | tee -a "$OUT/run.log"
tail -6 "$RAW/live.out" | tee -a "$OUT/run.log"
echo "live: control" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$MUT" python3.11 "$HERE/live_check.py" --sdk "$MUT" --out "$OUT/control" --name control >"$RAW/live-control.out" 2>&1
echo "live control exit code $? (must not be 0)" | tee -a "$OUT/control/run.log"
tail -12 "$RAW/live-control.out" | tee -a "$OUT/control/run.log"
echo "uptime at the end: $(uptime)" | tee -a "$OUT/run.log"
echo "== git status of the product tree (must print nothing) ==" | tee -a "$OUT/run.log"
git status --short sdk daemon aws-handler | tee -a "$OUT/run.log"
