#!/usr/bin/env bash
# COR-013: after `fleet.sh up` with FLEET_SIZE=3 (binary installed on m1..m3), enrol three controllers:
# m1 (init), m2 (joined with --ingress), m3 (joined). `machine invite --label` is for workers only, and a worker's
# socket does not serve `nca machine get`, so the labels other than ingress=true are set by label calls (check.py).
# The admin key goes to $LIVE_WORK/api_key (mode 600) and never to a log.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251}
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
if [ ! -s "$WORK/api_key" ]; then
  mx m1 nca --json init --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" | jget api_key >"$WORK/api_key"
  chmod 600 "$WORK/api_key"
fi
join() { # machine peer role invite-labels(--label k=v ...) join-extra...
  local m=$1 p=$2 role=$3 labels=$4; shift 4
  # shellcheck disable=SC2086
  mx "$p" nca --json machine invite --role "$role" $labels | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller "" --ingress
join m3 m2 controller ""
for i in $(seq 60); do
  n=$(mx m1 nca --json machines | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin)["items"] if m["state"]=="active"))' 2>/dev/null || echo 0)
  v=$(mx m1 nca --json cluster status | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["voter_ids"]))' 2>/dev/null || echo 0)
  [ "$n" = 3 ] && [ "$v" = 3 ] && break; sleep 3
done
mx m1 nca --json machines | python3 -c 'import json,sys; print("machines:", [(m["id"][-2:], m["state"], m["role"], m["ingress"], m["labels"]) for m in json.load(sys.stdin)["items"]])'
