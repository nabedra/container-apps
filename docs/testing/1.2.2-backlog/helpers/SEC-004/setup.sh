#!/usr/bin/env bash
# SEC-004 fixture, after `live prepare` (machines m1..m4, registry, client; this script adds m5):
#   cluster 1 = m1 (init), m2 (controller), m3 (worker); cluster 2 = m4, initialised on its own;
#   m5 = the joiner: a machine container with the nca daemon installed and left uninitialised.
# Keys go to $WORK/key1 and $WORK/key2 (mode 600), never to a log.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-e7c08286}
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
P=$LIVE_PREFIX
ctr() { printf '%s-%s' "$P" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
IMG=$(docker inspect "$(ctr m1)" --format '{{.Config.Image}}')

# m5, the joiner: same image and flags as the other machines
if ! docker inspect "$(ctr m5)" >/dev/null 2>&1; then
  docker run -d --name "$(ctr m5)" --hostname m5 --privileged --cgroupns=private --cpus 2 --memory 3g \
    --network "$P-net" --ip "$SUB.15" --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
    -v "$(ctr m5)-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro "$IMG" >/dev/null
  for i in $(seq 45); do mx m5 systemctl is-active --quiet multi-user.target && break; sleep 1; done
fi
for m in m1 m2 m3 m4 m5; do
  docker cp "$NCA_BIN" "$(ctr $m):/usr/local/bin/nca"
  mx $m nca install >/dev/null
  for i in $(seq 30); do mx $m test -S /run/nca/nca.sock && break; sleep 2; done
done
mx m1 nca --json init --name "${P}-one" --advertise "$SUB.11:7400" | jget api_key >"$WORK/key1"
join() { # machine peer role
  local m=$1 p=$2 role=$3; shift 3
  mx "$p" nca --json machine invite --role "$role" | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller
join m3 m2 worker
mx m4 nca --json init --name "${P}-two" --advertise "$SUB.14:7400" | jget api_key >"$WORK/key2"
chmod 600 "$WORK/key1" "$WORK/key2"
cp "$WORK/key1" "$WORK/api_key"   # the name live.py and `live client` read
chmod 600 "$WORK/api_key"
sleep 20
mx m1 nca --json machines | python3 -c 'import json,sys; print("cluster 1 machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
mx m4 nca --json machines | python3 -c 'import json,sys; print("cluster 2 machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
mx m5 nca status | head -5 || true
mx m5 sh -c 'nca --version; which curl openssl iptables update-ca-certificates python3 sqlite3 tcpdump || true'
