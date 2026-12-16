#!/usr/bin/env bash
# SEC-017: a fresh cluster of THREE Docker machines whose pod blocks are /29 (`nca init --machine-prefix 29`: 6 host
# addresses per block, the first is the bridge gateway, so 5 pod addresses), then the pod image in the fixture registry.
# Usage: NCA_BIN=binary bash up.sh OUT_DIR       (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE default to this record's)
# The bring-up itself is COR-070's up.sh (three machines, init flags passed through; the fixture's `live enroll` takes none).
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
export LIVE_MACHINES=3
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?usage: up.sh OUT_DIR}")"
mkdir -p "$OUT"
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
~/nca123/bin/live clean >/dev/null 2>&1
bash "$SELF/../COR-070/up.sh" "$OUT/up.log" --machine-prefix 29 || { tail -5 "$OUT/up.log"; exit 2; }
head -2 "$OUT/up.log"
ref=$(cat "$LIVE_WORK/registry-push-ref")           # 127.0.0.1:<port>/live/busybox:stable
base="${ref%busybox:stable}py017"
docker tag python:3.11-alpine "$base:1" && docker push "$base:1" >"$OUT/push.log" 2>&1 || { tail -3 "$OUT/push.log"; exit 2; }
docker image rm "$base:1" >/dev/null 2>&1
for m in m1 m2 m3; do
    docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/py017:1" >>"$OUT/push.log" 2>&1 || exit 2
done
sha256sum "$LIVE_WORK/nca" | tee "$OUT/binary.sha256"
docker exec "$LIVE_PREFIX-m1" nca version
uptime
