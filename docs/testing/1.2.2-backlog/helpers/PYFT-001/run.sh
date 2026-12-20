#!/usr/bin/env bash
# PYFT-001: leader loss needs no client reconfiguration. Three controllers + a worker on release nca-99c364ed, the
# check on the product SDK (5 episodes of each of 3 faults, 5 attached-controller stops, one frozen-controller probe),
# then the same check on an SDK copy that stays disconnected after the first failure (2 episodes of each fault, 1 stop).
# Usage: bash run.sh        (about 60 to 90 minutes; leaves nothing behind: `live clean` at the end)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyft001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed} PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYFT-001
MUT=${MUT:-$HOME/nca123/rel/mut-PYFT-001}
PY=${PY:-python3}
mkdir -p "$OUT/control"
{ date -u; uptime; "$PY" --version; sha256sum "$NCA_BIN" | cut -c1-16; } >"$OUT/uptime.txt" 2>&1
~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; ~/nca123/bin/live clean >/dev/null 2>&1; exit 2; }

"$PY" "$HERE/check.py" --out "$OUT" >"$OUT/run.log" 2>&1
echo "product exit $?" | tee -a "$OUT/uptime.txt"
tail -6 "$OUT/run.log"

# negative control: a cp -rL copy of the package, patched; the clone is never touched
rm -rf "$MUT"; mkdir -p "$MUT"
cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$MUT/nabedra_container_apps"
find "$MUT" -name __pycache__ -prune -exec rm -rf {} +
"$PY" "$HERE/mutate.py" "$MUT/nabedra_container_apps"
diff -ru "$REPO/sdk/python/src/nabedra_container_apps" "$MUT/nabedra_container_apps" -x __pycache__ >"$OUT/control/mutation.diff"
uptime >>"$OUT/uptime.txt"
"$PY" "$HERE/check.py" --sdk "$MUT" --rounds 2 --stop-rounds 1 --no-extra --out "$OUT/control" >"$OUT/control/run.log" 2>&1
echo "control exit $?" | tee -a "$OUT/uptime.txt"
tail -8 "$OUT/control/run.log"
rm -rf "$MUT"

uptime >>"$OUT/uptime.txt"
~/nca123/bin/live clean >"$OUT/clean.log" 2>&1
echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/uptime.txt"
rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines; status: $(git status --short sdk daemon aws-handler | wc -l) entries" ) | tee -a "$OUT/uptime.txt"
