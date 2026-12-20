#!/usr/bin/env bash
# EDGE-009: one full run on a fresh live cluster (4 machines, 3 controllers) with the daemon binary given.
#   bash run.sh LABEL BINARY      LABEL: product | control      BINARY: the patched daemon (see retention.patch, cursor-wins.patch)
# The timeline matters: the daemon under test trims events older than 400 s every 5 s. The first 100 events are made, then 90 s
# of quiet, then the other 400. About 400 s after the 100th event the log starts at event 100 (events 1..99 trimmed) while the
# 101st event is still 90 s from its own trimming. The checks run in that window.
set -uo pipefail
LABEL=${1:?label}; BIN=${2:?binary}
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=$BIN
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/../../evidence/assets/EDGE-009/$LABEL
mkdir -p "$OUT"
LIVE=~/nca123/bin/live
CO=/tmp/e9-$LABEL
phase() {  # phase NAME
    "$LIVE" client m2 env EDGE009_SUBNET="$LIVE_SUBNET_PREFIX" python3 - "$1" "$CO" <"$HERE/edge009.py" >>"$OUT/driver.log" 2>&1
    local rc=$?
    echo "phase $1 exit $rc at $(date -u +%T), uptime: $(uptime | sed 's/.*load average/load average/')" | tee -a "$OUT/driver.log"
    return $rc
}
{
    echo "label $LABEL; commit $(git -C "$HERE" rev-parse HEAD); binary $BIN sha256 $(sha256sum "$BIN" | cut -d' ' -f1)"
    echo "start $(date -u +%T); uptime: $(uptime | sed 's/.*load average/load average/')"
    echo "free on C: $(df -BG /mnt/c | tail -1 | awk '{print $4}')"
    echo "retention.patch sha256 $(sha256sum "$HERE/retention.patch" | cut -c1-16); cursor-wins.patch sha256 $(sha256sum "$HERE/cursor-wins.patch" | cut -c1-16)"
} >"$OUT/driver.log"
cat "$OUT/driver.log"
"$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; "$LIVE" clean >/dev/null 2>&1; exit 2; }
"$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; "$LIVE" clean >/dev/null 2>&1; exit 2; }
echo "cluster up $(date -u +%T), uptime: $(uptime | sed 's/.*load average/load average/')" | tee -a "$OUT/driver.log"
"$LIVE" cli m1 cluster status 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print("cluster status: voters", len(d["voter_ids"]), "leader", d["leader_id"])' | tee -a "$OUT/driver.log"
phase setup1 || { echo "setup1 failed"; exit 3; }
A=$(date +%s)
echo "quiet 90 s from $(date -u +%T)" | tee -a "$OUT/driver.log"
sleep 90
phase setup2 || { echo "setup2 failed"; exit 3; }
# 340 s after the 100th event: add what is missing to 500 (a daemon event may have taken part of the count), then wait for the trim
LEFT=$((A + 340 - $(date +%s))); [ "$LEFT" -gt 0 ] && sleep "$LEFT"
phase topup || { echo "topup failed"; exit 3; }
phase wait
phase test
RC=$?
mkdir -p "$OUT/client"
docker cp "$(docker ps -a --format '{{.Names}}' | grep "^$LIVE_PREFIX-client$"):$CO/." "$OUT/client/" >/dev/null 2>&1
echo "test exit $RC; end $(date -u +%T), uptime: $(uptime | sed 's/.*load average/load average/')" | tee -a "$OUT/driver.log"
"$LIVE" clean >"$OUT/clean.log" 2>&1
rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/driver.log"
exit $RC
