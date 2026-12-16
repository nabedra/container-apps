#!/usr/bin/env bash
# PYFT-007: the scripted part, then the live part on a fleet of 6 machines (release nca-99c364ed, by path), then the negative control on the
# same cluster. Everything of this prefix is removed at the end.
# Usage: bash run.sh        (about 20 minutes; prefix nca-bl-pyft007, subnet 172.31.238; needs Docker, no sudo)
# The expectations are in the headers of scripted.py and live_check.py. One full run, one control; nothing is rerun unless the harness failed.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyft007} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed} FLEET_SIZE=6
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-007/rerun   # second attempt; the first attempt's data is in ../
FLEET=$HERE/../shared/fleet.sh
PY=${PY:-python3}
mkdir -p "$OUT/scripted" "$OUT/live" "$OUT/control"
cd "$REPO"

{
    echo "commit $(git rev-parse HEAD)"; echo "binary $(sha256sum "$NCA_BIN" | cut -c1-16) $("$NCA_BIN" --version 2>&1 | head -1)"
    echo "python $("$PY" --version 2>&1) openssl $(openssl version)"; docker version --format 'host docker {{.Server.Version}}'
    "$PY" - <<'EOF'
import hashlib, os
root = "sdk/python/src"
d = hashlib.sha256()
for base, dirs, files in sorted(os.walk(root)):
    dirs[:] = sorted(x for x in dirs if x != "__pycache__")
    for n in sorted(files):
        if n.endswith(".py"):
            p = os.path.join(base, n); d.update(os.path.relpath(p, root).encode()); d.update(open(p, "rb").read())
print("sdk tree sha256 (names and bytes of *.py, without a leading nabedra_container_apps/ prefix): " + d.hexdigest())
EOF
    echo "uptime at the start: $(uptime)"
} >"$OUT/env.txt" 2>&1

echo "== scripted part" | tee "$OUT/run.log"
"$PY" "$HERE/scripted.py" "$OUT/scripted" >"$OUT/scripted/run.log" 2>&1
echo "scripted exit $?" | tee -a "$OUT/run.log"
tail -2 "$OUT/scripted/run.log" | tee -a "$OUT/run.log"

echo "== fleet" | tee -a "$OUT/run.log"
bash "$FLEET" clean >/dev/null 2>&1
bash "$FLEET" up "$OUT/live/up.log" || { tail -5 "$OUT/live/up.log"; exit 2; }
"$PY" "$HERE/cluster.py" >"$OUT/live/enroll.log" 2>&1 || { tail -5 "$OUT/live/enroll.log"; bash "$FLEET" clean >/dev/null 2>&1; exit 2; }
cat "$OUT/live/enroll.log" | tee -a "$OUT/run.log" | tail -3

echo "== live part (product)" | tee -a "$OUT/run.log"
echo "uptime before the live part: $(uptime)" >>"$OUT/env.txt"
"$PY" "$HERE/live_check.py" "$OUT/live" >"$OUT/live/run.log" 2>&1
echo "live exit $?" | tee -a "$OUT/run.log"
tail -2 "$OUT/live/run.log" | tee -a "$OUT/run.log"
echo "uptime after the live part: $(uptime)" >>"$OUT/env.txt"

echo "== negative control (SDK copy that ignores timeout)" | tee -a "$OUT/run.log"
TMP=$(mktemp -d /tmp/nca-bl-pyft007-mut.XXXXXX)
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
"$PY" "$HERE/mutate.py" "$TMP/src" >"$OUT/control/tree.sha256"
for f in _common.py _machines.py; do
    diff -u "sdk/python/src/nabedra_container_apps/$f" "$TMP/src/nabedra_container_apps/$f"
done >"$OUT/control/mutation.diff"
NCA_SDK_SRC="$TMP/src" "$PY" "$HERE/live_check.py" "$OUT/control" --control >"$OUT/control/run.log" 2>&1
echo "control exit $? (must not be 0)" | tee -a "$OUT/run.log"
tail -5 "$OUT/control/run.log" | tee -a "$OUT/run.log"
rm -rf "$TMP"
echo "uptime at the end: $(uptime)" >>"$OUT/env.txt"

echo "== product tree after the control (must print nothing)" | tee -a "$OUT/run.log"
git status --short sdk daemon aws-handler | tee -a "$OUT/run.log"
bash "$FLEET" clean >/dev/null 2>&1
rm -rf "$LIVE_WORK"
echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/run.log"
