#!/usr/bin/env bash
# SEC-045: after `LIVE_MACHINES=3 live prepare`, enrol three controllers: m1 (init), m2 (joined with --ingress) and m3
# (joined as a controller, no --ingress). The fixture has no m4. Three voters, so one daemon can be restarted at a time
# without losing the quorum. The admin key goes to $LIVE_WORK/api_key (mode 600) and never to a log.
set -euo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${NCA_BIN:?}"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
"$WORK/nca" --version
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
for m in m1 m2 m3; do
  docker cp "$WORK/nca" "$(ctr $m):/usr/local/bin/nca"
  mx $m nca install >/dev/null
  for i in $(seq 30); do mx $m test -S /run/nca/nca.sock && break; sleep 2; done
done
mx m1 nca --json init --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" | jget api_key >"$WORK/api_key"
chmod 600 "$WORK/api_key"
join() { # machine peer role extra...
  local m=$1 p=$2 role=$3; shift 3
  mx "$p" nca --json machine invite --role "$role" | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller --ingress
join m3 m2 controller
for i in $(seq 40); do
  n=$(mx m1 nca --json machines | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin)["items"] if m["state"]=="active"))' 2>/dev/null || echo 0)
  [ "$n" = 3 ] && break; sleep 3
done
mx m1 nca --json machines | python3 -c 'import json,sys; print("machines:", [(m["id"][-2:], m["state"], m["role"], m["ingress"]) for m in json.load(sys.stdin)["items"]])'
mx m1 nca --json cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("voters:", len(d["voter_ids"]))'
