#!/usr/bin/env bash
# SEC-010 fixture, after `live prepare`:
#   cluster 1 = m1 (init), m2 (controller, ingress), m3 (worker); cluster 2 = m4, initialised on its own.
#   Both clusters get the admin name nca-real.test (nca init --admin-san), so a redirect of that name to the
#   second cluster meets a certificate that covers the name and fails only on the CA.
#   A client container (the machine image, no daemon) with the CLI, curl, openssl, tcpdump and iptables.
# Keys go to $WORK/key1 and $WORK/key2 (mode 600), never to a log.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec010} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
P=$LIVE_PREFIX
ctr() { printf '%s-%s' "$P" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
for m in m1 m2 m3 m4; do
  docker cp "$NCA_BIN" "$(ctr $m):/usr/local/bin/nca"
  mx $m nca install >/dev/null
  for i in $(seq 30); do mx $m test -S /run/nca/nca.sock && break; sleep 2; done
done
mx m1 nca --json init --name "${P}-one" --advertise "$SUB.11:7400" --admin-san nca-real.test | jget api_key >"$WORK/key1"
join() { # machine peer role extra...
  local m=$1 p=$2 role=$3; shift 3
  mx "$p" nca --json machine invite --role "$role" | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller --ingress
join m3 m2 worker
mx m4 nca --json init --name "${P}-two" --advertise "$SUB.14:7400" --admin-san nca-real.test | jget api_key >"$WORK/key2"
chmod 600 "$WORK/key1" "$WORK/key2"
sleep 20
mx m1 nca --json machines | python3 -c 'import json,sys; print("cluster 1 machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
mx m4 nca --json machines | python3 -c 'import json,sys; print("cluster 2 machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
# the client
IMG=$(docker inspect "$(ctr m1)" --format '{{.Config.Image}}')
docker rm -f "$P-cli" >/dev/null 2>&1 || true
docker run -d --name "$P-cli" --network "$P-net" --ip "$SUB.31" --cap-add NET_ADMIN --cpus 1 --memory 512m \
  --entrypoint sleep "$IMG" infinity >/dev/null
docker cp "$NCA_BIN" "$P-cli:/usr/local/bin/nca"
docker exec "$P-cli" sh -c 'nca --version; id -u; which curl openssl tcpdump iptables update-ca-certificates'
