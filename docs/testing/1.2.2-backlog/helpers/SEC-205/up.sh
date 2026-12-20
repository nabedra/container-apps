#!/usr/bin/env bash
# SEC-205: three Docker machines (m1 init, m2 joined with --ingress, m3 controller), the fixture registry and two pod images.
# Usage: NCA_BIN=binary bash up.sh OUT_DIR   (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE default to this record's)
#   live/py205:1  python:3.11-alpine as it is
#   live/py205:2  the same image plus one layer (a different image for the rolling update)
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec205} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t15}
export LIVE_MACHINES=3 NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-468cc045} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?usage: up.sh OUT_DIR}")"
mkdir -p "$OUT"
{ echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"; uptime; } >"$OUT/up.log"
~/nca123/bin/live prepare >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
bash "$SELF/../SEC-044/enroll.sh" >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
for t in 1 2; do
    ref=$port/live/py205:$t
    if [ $t = 1 ]; then docker tag python:3.11-alpine "$ref"
    else printf 'FROM python:3.11-alpine\nRUN echo second-image > /second-image\n' | docker build -q -t "$ref" - >>"$OUT/up.log" 2>&1; fi
    docker push "$ref" >>"$OUT/push.log" 2>&1 || { tail -3 "$OUT/push.log"; exit 2; }
    docker image rm "$ref" >/dev/null 2>&1
done
sha256sum "$LIVE_WORK/nca" | tee "$OUT/binary.sha256"
docker exec "$LIVE_PREFIX-m1" nca version
tail -3 "$OUT/up.log"
