#!/usr/bin/env bash
# PYSEC-006, live part: 3 controllers and a worker (nca-468cc045, second attempt: output under evidence/assets/PYSEC-006/rerun) behind a forwarding proxy in the check process; then the
# same check on a copy of the SDK that keeps the last request body, on a fresh cluster. Removes its clusters.
# Usage: bash live.sh        (WSL; about 10 minutes)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pysec006 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t4
export NCA_BIN=$HOME/nca123/rel/nca-468cc045
export NCA_FIXTURE_IMAGE=$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-006/rerun"
mkdir -p "$OUT/live" "$OUT/control/live"
cd "$REPO"
cleanup() {
    "$LIVE" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
    rm -rf "$WORK"
}
trap cleanup EXIT
up() {
    if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
        echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
    fi
    "$LIVE" prepare 2>&1 | tail -1 || exit 2
    "$LIVE" enroll 2>&1 | tail -1
    [ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
}
echo "commit $(git rev-parse HEAD)  binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)  uptime $(uptime)"
up
"$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"][:8], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]'
python3 "$HERE/check.py" --part proof,live --out "$OUT/live" --tag "real SDK, live" > /dev/null
echo "live check on this clone: exit $?"
echo "uptime $(uptime)"
"$LIVE" clean >/dev/null 2>&1; rm -rf "$WORK"
up
TMP="$(mktemp -d /tmp/nca-bl-pysec006.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --part proof,live --out "$OUT/control/live" --tag "control, live: transport keeps the last request body" > /dev/null
echo "live control: exit $? (must not be 0)"
rm -rf "$TMP"
echo "uptime $(uptime)"
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
