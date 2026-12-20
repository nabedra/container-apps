#!/usr/bin/env bash
# PYSEC-004, live part: 3 controllers and a worker (nca-2d68f36e, second attempt), the end-to-end suite and the checks of check.py.
# Usage: bash live.sh        (WSL; about 25 minutes; removes its cluster)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pysec004 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t3
export NCA_BIN=$HOME/nca123/rel/nca-2d68f36e
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
W="${PYSEC004_WORK:-$HOME/nca123/pysec004-work}"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-004/rerun/live"
mkdir -p "$W" "$OUT"
cd "$REPO"
cleanup() {
    "$LIVE" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
    rm -rf "$WORK"
}
trap cleanup EXIT
if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
echo "commit $(git rev-parse HEAD)  binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)  uptime $(uptime)"
"$LIVE" prepare 2>&1 | tail -1 || exit 2
"$LIVE" enroll 2>&1 | tail -1
[ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
"$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"][:8], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]'
rm -rf "$W/venv-live"
python3 -m venv --without-pip "$W/venv-live"
SITE="$("$W/venv-live/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$SITE/"
find "$SITE/nabedra_container_apps" -name __pycache__ -prune -exec rm -rf {} +
( cd "$SITE" && find nabedra_container_apps -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1 | sed 's/^/package tree sha256 (names and file hashes): /' )
NCA_SDK_SRC="$SITE" "$W/venv-live/bin/python" -B "$HERE/check.py" --part proof,live --out "$OUT" --tag "real SDK, live" > /dev/null
echo "live check: exit $?"
echo "uptime $(uptime)"
rm -rf "$W/venv-live"
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
