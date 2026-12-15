#!/usr/bin/env bash
# COR-027: after `live prepare`, make cluster 1 (m1, m2, m3) and cluster 2 (m4 alone).
# Keys go to $LIVE_WORK/key1 and key2 (mode 600), never to a log.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor027} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t8}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
for m in m1 m2 m3 m4; do
  docker cp "$NCA_BIN" "$(ctr $m):/usr/local/bin/nca"
  mx $m nca install >/dev/null
  for i in $(seq 30); do mx $m test -S /run/nca/nca.sock && break; sleep 2; done
done
# cluster 1
mx m1 nca --json init --name "${LIVE_PREFIX}-one" --advertise "$SUB.11:7400" | jget api_key >"$WORK/key1"
join() { # machine peer role extra...
  local m=$1 p=$2 role=$3; shift 3
  mx "$p" nca --json machine invite --role "$role" | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller --ingress
join m3 m2 worker
# cluster 2: one machine of its own
mx m4 nca --json init --name "${LIVE_PREFIX}-two" --advertise "$SUB.14:7400" | jget api_key >"$WORK/key2"
chmod 600 "$WORK/key1" "$WORK/key2"
sleep 20
mx m1 nca --json machines | python3 -c 'import json,sys; print("cluster 1 machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
mx m4 nca --json machines | python3 -c 'import json,sys; print("cluster 2 machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
