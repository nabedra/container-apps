#!/usr/bin/env bash
# PYCOR-013: the check on the SDK of this clone (scripted part, then a live cluster of 3 controllers and 1 worker behind a
# counting TCP proxy), then the same check on a copy of the SDK whose lists are lazy sequences.
# Usage: bash run.sh      (python3 = 3.14; about 20 minutes plus the cluster: needs ~/nca123/bin/live and Docker)
#   LIVE_PREFIX=nca-bl-pycor013 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t11 NCA_BIN=~/nca123/rel/nca-99c364ed
#   SKIP_UP=1 reuses a running cluster of the prefix; KEEP=1 leaves the cluster and the mutant in place.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-013"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t11}
PARTS=${PARTS:-scripted,live-setup,live}; LOG=${LOG:-run.log}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
MUT="$HOME/nca123/rel/mut-PYCOR-013"
mkdir -p "$OUT/control"
cd "$REPO"
if docker network ls --format '{{.Name}}' | grep -q "^$LIVE_PREFIX" && [ "${SKIP_UP:-0}" != 1 ]; then echo "prefix $LIVE_PREFIX already in use" >&2; exit 2; fi
if [ "${SKIP_UP:-0}" != 1 ]; then
    for net in $(docker network ls -q); do
        docker network inspect "$net" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | grep -q "172.31.${LIVE_SUBNET_PREFIX##*.}\." && { echo "subnet in use" >&2; exit 2; }
    done
    ~/nca123/bin/live prepare >"$REPO/.run/PYCOR-013-prepare.log" 2>&1 && ~/nca123/bin/live enroll >"$REPO/.run/PYCOR-013-enroll.log" 2>&1 || { tail -5 "$REPO/.run/PYCOR-013-prepare.log"; echo "cluster did not come up" >&2; exit 2; }
fi
tree_hash() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\0' "$f"; cat "$f"; printf '\0'; done | sha256sum | cut -d' ' -f1); }
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_hash sdk/python/src)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/$LOG"
python3 "$HERE/check.py" --parts "$PARTS" --out "$OUT" 2>&1 | tee -a "$OUT/$LOG"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/$LOG"
echo "uptime $(uptime)" | tee -a "$OUT/$LOG"

rm -rf "$MUT"; mkdir -p "$MUT"
cp -rL sdk/python/src "$MUT/src"
find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$MUT/src" | tee "$OUT/control/run.log"
echo "== negative control: a copy of the SDK whose lists are lazy sequences ==" | tee -a "$OUT/control/run.log"
for f in _transport.py _common.py; do diff -u sdk/python/src/nabedra_container_apps/$f "$MUT/src/nabedra_container_apps/$f"; done | tee -a "$OUT/control/run.log"
cp "$OUT/state.json" "$OUT/control/state.json"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$MUT/src" python3 "$HERE/check.py" --parts scripted,live --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
if [ "${KEEP:-0}" != 1 ]; then
    rm -rf "$MUT"
    ~/nca123/bin/live clean >"$REPO/.run/PYCOR-013-clean.log" 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/$LOG"
fi
