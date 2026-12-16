#!/usr/bin/env bash
# PYCOR-001: the check on the SDK of this clone against a live cluster of 3 controllers and 1 worker behind four counting
# TCP proxies, with a tcpdump capture of the cluster bridge, then the same check (part A) on a copy of the SDK that reads the
# leader from status() and connects to it.
# Usage: bash run.sh      (python3 = 3.14; about 15 minutes plus the cluster: needs ~/nca123/bin/live, Docker, sudo tcpdump)
#   LIVE_PREFIX=nca-bl-pycor001 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t11 NCA_BIN=~/nca123/rel/nca-99c364ed
#   SKIP_UP=1 reuses a running cluster of the prefix; KEEP=1 leaves the cluster in place.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-001"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t11}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
MUT="$HOME/nca123/rel/mut-PYCOR-001"
mkdir -p "$OUT/control" "$REPO/.run"
cd "$REPO"
if [ "${SKIP_UP:-0}" != 1 ]; then
    if docker network ls --format '{{.Name}}' | grep -q "^$LIVE_PREFIX"; then echo "prefix $LIVE_PREFIX already in use" >&2; exit 2; fi
    ~/nca123/bin/live prepare >"$REPO/.run/PYCOR-001-prepare.log" 2>&1 && ~/nca123/bin/live enroll >"$REPO/.run/PYCOR-001-enroll.log" 2>&1 || { tail -5 "$REPO/.run/PYCOR-001-prepare.log"; echo "cluster did not come up" >&2; exit 2; }
fi
NET=$(docker network ls --filter "name=${LIVE_PREFIX}-net" -q)
BR="br-$NET"
start_cap() { sudo tcpdump -i "$BR" -nn -tt -q -l 'tcp port 7400' >"$1" 2>/dev/null & CAPPID=$!; sleep 1; }
stop_cap() { sleep 1; sudo pkill -f "tcpdump -i $BR -nn"; wait "$CAPPID" 2>/dev/null; gzip -f "$1"; }
tree_hash() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\0' "$f"; cat "$f"; printf '\0'; done | sha256sum | cut -d' ' -f1); }
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  tcpdump $(tcpdump --version 2>&1 | head -1)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_hash sdk/python/src)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
start_cap "$OUT/capture.txt"
TAG=${TAG_MAIN:-a} python3 "$HERE/check.py" --parts "${PARTS:-A,B,C}" --out "$OUT" --capture "$OUT/capture.txt" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
stop_cap "$OUT/capture.txt"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

rm -rf "$MUT"; mkdir -p "$MUT"
cp -rL sdk/python/src "$MUT/src"
find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$MUT/src/nabedra_container_apps" | tee "$OUT/control/run.log"
echo "== negative control: a copy of the SDK whose status() reads the leader and connects to it ==" | tee -a "$OUT/control/run.log"
for f in cluster.py _transport.py; do diff -u sdk/python/src/nabedra_container_apps/$f "$MUT/src/nabedra_container_apps/$f"; done | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
start_cap "$OUT/control/capture.txt"
NCA_SDK_SRC="$MUT/src" TAG=${TAG_CONTROL:-c} python3 "$HERE/check.py" --parts A --out "$OUT/control" --capture "$OUT/control/capture.txt" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
stop_cap "$OUT/control/capture.txt"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
if [ "${KEEP:-0}" != 1 ]; then
    rm -rf "$MUT"
    ~/nca123/bin/live clean >"$REPO/.run/PYCOR-001-clean.log" 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/run.log"
fi
