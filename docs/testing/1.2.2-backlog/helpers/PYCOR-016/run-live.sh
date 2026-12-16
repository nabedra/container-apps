#!/usr/bin/env bash
# PYCOR-016: the live part alone (a cluster of 3 controllers and a worker behind a counting proxy, then removed), for the
# product and for the copy whose apps.status caches for 5 s. run.sh runs the same commands after the scripted part; this
# one reran the live part once after the L3 correction (the proxy cannot carry a stream, so the 30 events of the pool
# come from the direct client).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-016"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor016} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
MUT="$HOME/nca123/rel/mut-PYCOR-016"
RAW="$REPO/.run/PYCOR-016-raw2"
LIVE=~/nca123/bin/live
mkdir -p "$OUT/control" "$RAW"
cd "$REPO"
cleanup() {
    "$LIVE" clean >>"$RAW/clean.log" 2>&1
    rm -rf "$MUT" "$HOME/nca123/live-$LIVE_PREFIX"
}
trap cleanup EXIT
{ echo "commit $(git rev-parse HEAD)"; echo "uptime at the start: $(uptime)"; } | tee "$OUT/run-live.log"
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
diff -u sdk/python/src/nabedra_container_apps/_apps.py "$MUT/nabedra_container_apps/_apps.py" >"$OUT/control/mutation.diff"
echo "mutant tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" "$MUT/nabedra_container_apps")" | tee -a "$OUT/run-live.log"
if [ "${SKIP_UP:-0}" != 1 ]; then { "$LIVE" prepare && "$LIVE" enroll; } >"$RAW/cluster-up.log" 2>&1 || { echo "cluster did not come up"; tail -5 "$RAW/cluster-up.log"; exit 2; }; fi
"$LIVE" cli m1 cluster status 2>&1 | head -20 >"$OUT/cluster-status.txt"
"$LIVE" cli m1 version 2>&1 | head -3 >"$OUT/cluster-version.txt"
echo "live: product" | tee -a "$OUT/run-live.log"
python3.11 "$HERE/live_check.py" --out "$OUT" --name product >"$RAW/live.out" 2>&1
echo "live exit code $?" | tee -a "$OUT/run-live.log"
tail -6 "$RAW/live.out" | tee -a "$OUT/run-live.log"
echo "live: control" | tee -a "$OUT/run-live.log"
NCA_SDK_SRC="$MUT" python3.11 "$HERE/live_check.py" --sdk "$MUT" --out "$OUT/control" --name control >"$RAW/live-control.out" 2>&1
echo "live control exit code $? (must not be 0)" | tee -a "$OUT/run-live.log"
tail -12 "$RAW/live-control.out" | tee -a "$OUT/run-live.log"
echo "uptime at the end: $(uptime)" | tee -a "$OUT/run-live.log"
git status --short sdk daemon aws-handler | tee -a "$OUT/run-live.log"
