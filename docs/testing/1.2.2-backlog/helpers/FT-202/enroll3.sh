#!/usr/bin/env bash
# FT-202: after `fleet.sh up` with FLEET_SIZE=3, make m1..m3 one cluster of three controllers
# (m1 and m2 ingress). The admin key goes to $LIVE_WORK/api_key (mode 600) and to no log.
set -euo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
mx() {
  local m=$1
  shift
  timeout 120 docker exec -i "$LIVE_PREFIX-$m" "$@"
}
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
mx m1 nca --json init --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" | jget api_key >"$WORK/api_key"
chmod 600 "$WORK/api_key"
join() { # machine peer extra...
  local m=$1 p=$2
  shift 2
  mx "$p" nca --json machine invite --role controller | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 --ingress
join m3 m2
for _ in $(seq 60); do
  n=$(mx m1 nca --json cluster status | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["voter_ids"]))' 2>/dev/null || echo 0)
  a=$(mx m1 nca --json machines | python3 -c 'import json,sys; print(sum(m["state"]=="active" for m in json.load(sys.stdin)["items"]))' 2>/dev/null || echo 0)
  [ "$n" = 3 ] && [ "$a" = 3 ] && break
  sleep 3
done
echo "voters $n, active machines $a"
mx m1 nca --json machines | python3 -c 'import json,sys
for m in json.load(sys.stdin)["items"]:
    print("machine", m["id"][-2:], m["state"], m["role"], "ingress", m["ingress"])'
mx m1 nca --json cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("leader", str(s.get("leader_id"))[-2:], "voters", [str(v)[-2:] for v in s["voter_ids"]])'
[ "$n" = 3 ] && [ "$a" = 3 ]
