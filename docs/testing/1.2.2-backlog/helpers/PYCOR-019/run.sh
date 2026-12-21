#!/usr/bin/env bash
# PYCOR-019. Usage: run.sh full | control | clean      (WSL; about 10 minutes each)
#   full     cluster of 4 machines (3 controllers) on release nca-99c364ed, scripted part, live part
#   control  the same two parts with an SDK copy that drops empty lines (same cluster, same apps; nothing is deployed again)
#   clean    remove the cluster and the mutant copy, and list what is left with the prefix
set -uo pipefail
export LIVE_PREFIX=nca-bl-pycor019 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t4
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
LIVE=$HOME/nca123/bin/live
MUT=$HOME/nca123/rel/mut-PYCOR-019
WORK=$HOME/nca123/live-$LIVE_PREFIX
ASSETS=$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-019
cd "$REPO"
mode=${1:?full|control|clean}
case $mode in
full)
    OUT=$ASSETS/full; mkdir -p "$OUT"; exec > >(tee "$OUT/run.log") 2>&1
    echo "commit $(git rev-parse HEAD); product binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "uptime start: $(uptime)"
    if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
        echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
    fi
    "$LIVE" prepare 2>&1 | tail -2 || exit 2
    "$LIVE" enroll 2>&1 | tail -3
    [ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
    "$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"])'
    "$LIVE" cli m1 version 2>/dev/null | head -2
    python3 "$HERE/scripted.py" "$OUT/scripted" 2>&1 | tee "$OUT/scripted.log" | cut -c1-700 | tail -4
    python3 "$HERE/livecheck.py" all "$OUT/live" 2>&1 | tee "$OUT/live.log" | cut -c1-500 | tail -12
    echo "uptime end: $(uptime)"
    ;;
control)
    OUT=$ASSETS/control; mkdir -p "$OUT"; exec > >(tee "$OUT/run.log") 2>&1
    echo "uptime start: $(uptime)"
    python3 "$HERE/mutate.py" "$REPO/sdk/python/src" "$MUT" | tee "$OUT/mutant.diff"
    ( cd "$REPO" && git diff --stat -- sdk daemon | tail -2; echo "git diff of the product tree above (empty = untouched)" )
    NCA_SDK_SRC=$MUT python3 "$HERE/scripted.py" "$OUT/scripted" 2>&1 | tee "$OUT/scripted.log" | cut -c1-500 | tail -40
    NCA_SDK_SRC=$MUT python3 "$HERE/livecheck.py" read "$OUT/live" 2>&1 | tee "$OUT/live.log" | cut -c1-500 | tail -30
    echo "uptime end: $(uptime)"
    ;;
clean)
    "$LIVE" clean >/dev/null 2>&1
    rm -rf "$WORK" "$MUT"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), images $(docker images --format '{{.Repository}}' | grep -c "$LIVE_PREFIX")"
    ls -d "$MUT" "$WORK" 2>&1 | head -2
    echo "uptime $(uptime)"
    ;;
esac
