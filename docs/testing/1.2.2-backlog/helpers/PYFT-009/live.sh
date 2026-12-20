#!/usr/bin/env bash
# PYFT-009, live part: a cluster of 3 controllers (m1, m2, m4) and a worker (m3) on release nca-99c364ed; probe of the driver, run A (daemon of m1
# restarted 3 times, proxy cuts), run B (daemon of the leader restarted 3 times), then the control (patched SDK, 100 s). Expectations: expectations.md.
# Usage: bash live.sh        (WSL; about 25 minutes; removes its cluster)
#        PARTS=probe,A,B,CONTROL (default); the control needs ~/nca123/rel/mut-PYFT-009/M2/src (made by run_scripted.sh)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pyft009 LIVE_SUBNET_PREFIX=172.31.246 LIVE_CLONE=t15
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
PARTS=${PARTS:-probe,A,B,CONTROL}
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-009/live"
mkdir -p "$OUT"
cd "$REPO"
exec > >(tee -a "$OUT/run.log") 2>&1

cleanup() {
    echo "== cleaning up =="
    "$LIVE" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
    rm -rf "$WORK"
    echo "uptime $(uptime)"
}
trap cleanup EXIT

echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
echo "sdk tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" sdk/python/src/nabedra_container_apps)"
echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
echo "uptime $(uptime)"
if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
echo "== prepare and enroll =="
"$LIVE" prepare 2>&1 | tail -2 || exit 2
"$LIVE" enroll 2>&1 | tail -3
[ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
"$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "leader", s["leader_id"])'
"$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]'
echo "journal of m1 around a request (does the daemon log requests?):"
docker exec "$LIVE_PREFIX-m1" journalctl -u nca -n 5 --no-pager 2>&1 | cut -c1-160 | sed 's/[A-Za-z0-9_-]\{30,\}/<redacted>/g'

FAILED=0
if [[ ",$PARTS," == *,probe,* ]]; then
    echo "== probe of the driver =="
    python3 "$HERE/live_watch.py" probe --out "$OUT/probe" || FAILED=$((FAILED + 1))
fi
for RUN in A B; do
    if [[ ",$PARTS," == *,$RUN,* ]]; then
        echo "== run $RUN =="
        python3 "$HERE/live_watch.py" run --run "$RUN" --out "$OUT/run-$RUN" || FAILED=$((FAILED + 1))
        echo "uptime $(uptime)"
        echo "cluster after run $RUN:"
        "$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "quorum", s["quorum_available"], "leader", s["leader_id"])'
    fi
done
if [[ ",$PARTS," == *,CONTROL,* ]]; then
    M2="$HOME/nca123/rel/mut-PYFT-009/M2/src"
    echo "== control: the SDK copy M2 (reconnects with the original cursor, drops nothing) =="
    echo "mutant tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" "$M2/nabedra_container_apps")"
    NCA_SDK_SRC="$M2" python3 "$HERE/live_watch.py" run --run CONTROL --out "$OUT/control"
    echo "control exit code $? (must not be 0)"
fi
echo "== result: $FAILED part(s) of the real SDK with failed expectations =="
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
exit "$FAILED"
