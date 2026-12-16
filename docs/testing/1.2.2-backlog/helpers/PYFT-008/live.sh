#!/usr/bin/env bash
# PYFT-008, live part: a cluster of 3 controllers (m1, m2, m4) and a worker (m3) on release nca-99c364ed; the SDK of this clone runs on
# the WSL host and connects to m2 (172.31.235.12:7400); `ss` on the host sees its sockets. Then the same "leave" cases on a copy of the SDK
# in which a released stream keeps its connection (the negative control, mutate.py).
# Usage: bash live.sh        (WSL; about 6 minutes; removes its cluster)
# Expectations are in live_check.py. Here: the cluster has 3 voters and 4 active machines on the binary named below.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pyft008 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t2
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
PARTS=${PARTS:-follow,leave,control}   # PARTS=follow SUB=rerun-follow: the one rerun of the follow part
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-008/${SUB:-live}"
mkdir -p "$OUT"
cd "$REPO"
exec > >(tee "$OUT/run.log") 2>&1

TMP=""
cleanup() {
    echo "== cleaning up =="
    "$LIVE" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
    rm -rf "$WORK" "$TMP"
    echo "uptime $(uptime)"
}
trap cleanup EXIT

echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  $(ss -V 2>&1 | head -1)"
echo "sdk tree sha256 $(python3 "$HERE/tree_sha.py" sdk/python/src/nabedra_container_apps)"
echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
echo "uptime $(uptime)"
if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
echo "== prepare and enroll =="
"$LIVE" prepare 2>&1 | tail -2 || exit 2
"$LIVE" enroll 2>&1 | tail -3
[ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
echo "== cluster =="
"$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "leader", s["leader_id"])'
"$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]'

SUB=$LIVE_SUBNET_PREFIX
export NCA_ENDPOINT="https://$SUB.12:7400" NCA_FIXTURE_IMAGE="$SUB.29:5000/live/busybox:stable" PYFT008_STATE="$WORK/pyft008-state.json"
NCA_API_KEY=$(cat "$WORK/api_key"); export NCA_API_KEY
timeout 5 bash -c "</dev/tcp/$SUB.12/7400" && echo "m2 $SUB.12:7400 reachable from the host"

TMP="$(mktemp -d /tmp/nca-bl-pyft008-live.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src"

FAILED=0
echo "== setup: jobs and an app =="
python3 "$HERE/live_check.py" setup || exit 2
if [[ ",$PARTS," == *,follow,* ]]; then
    echo "== follow (real SDK) =="
    python3 "$HERE/live_check.py" follow --out "$OUT/follow.json" || FAILED=$((FAILED + 1))
    echo "uptime $(uptime)"
fi
if [[ ",$PARTS," == *,leave,* ]]; then
    echo "== leave (real SDK) =="
    python3 "$HERE/live_check.py" leave --out "$OUT/leave.json" || FAILED=$((FAILED + 1))
    echo "uptime $(uptime)"
fi
if [[ ",$PARTS," == *,control,* ]]; then
    echo "== leave on the negative control (a copy of the SDK whose released streams keep their connection) =="
    echo "mutant tree sha256 $(python3 "$HERE/tree_sha.py" "$TMP/src/nabedra_container_apps")"
    NCA_SDK_SRC="$TMP/src" python3 "$HERE/live_check.py" leave --out "$OUT/control-leave.json"
    echo "control exit code $? (must not be 0)"
fi
echo "== teardown =="
python3 "$HERE/live_check.py" teardown
echo "== result: $FAILED part(s) of the real SDK with failed expectations =="
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
exit "$FAILED"
