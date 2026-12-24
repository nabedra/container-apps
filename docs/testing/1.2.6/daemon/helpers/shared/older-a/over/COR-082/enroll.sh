#!/usr/bin/env bash
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/COR-082/enroll.sh: `nca setup` for `nca install` and `nca init`.
# COR-082: after `live prepare`, enrol three machines: m1 (init, ingress), m2 (joined with --ingress, controller)
# and m3 (joined without --ingress, worker). m4 of the fixture is left without the daemon.
# The admin key goes to $LIVE_WORK/api_key (mode 600) and never to a log.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor082} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 300 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
install -m 755 "$NCA_BIN" "$WORK/nca"  # the ingress runs as a user of its own
"$WORK/nca" --version
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
for m in m1 m2 m3; do
  docker cp "$WORK/nca" "$(ctr $m):/usr/local/bin/nca"
done
mx m1 nca --json setup --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" | jget api_key >"$WORK/api_key"
chmod 600 "$WORK/api_key"
join() { # machine peer role extra...
  local m=$1 p=$2 role=$3; shift 3
  mx "$p" nca --json machine invite --role "$role" | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller --ingress
join m3 m2 worker
for i in $(seq 40); do
  n=$(mx m1 nca --json machines | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin)["items"] if m["state"]=="active"))' 2>/dev/null || echo 0)
  [ "$n" = 3 ] && break; sleep 3
done
mx m1 nca --json machines | python3 -c 'import json,sys; print("machines:", [(m["id"][-2:], m["state"], m["role"], m["ingress"]) for m in json.load(sys.stdin)["items"]])'
