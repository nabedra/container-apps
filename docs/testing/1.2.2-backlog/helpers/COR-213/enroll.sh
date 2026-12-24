#!/usr/bin/env bash
# COR-213: after `live prepare`, three Docker machines: m1 (init, ingress), m2 (controller, ingress), m3 (controller).
# The fixture's fourth machine is removed. Nothing is on a tmpfs that the fixture does not put there itself (/run,
# /tmp): the machines' state and their inner Docker are on the host's disk. The admin key goes to $LIVE_WORK/api_key (mode 600) and never to a log.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor213} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
umask 077
docker rm -f -v "$(ctr m4)" >/dev/null
docker volume rm "$(ctr m4)-docker" >/dev/null
install -m 700 "$NCA_BIN" "$WORK/nca"
"$WORK/nca" --version
sha256sum "$WORK/nca" | tee "$WORK/candidate.sha256"
for m in m1 m2 m3; do
    docker cp "$WORK/nca" "$(ctr $m):/usr/local/bin/nca"
    mx $m nca install >/dev/null
    for i in $(seq 30); do mx $m test -S /run/nca/nca.sock && break; sleep 2; done
done
mx m1 nca --json init --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" | jget api_key >"$WORK/api_key"
chmod 600 "$WORK/api_key"
join() { # machine peer role extra...
    local m=$1 p=$2 role=$3
    shift 3
    mx "$p" nca --json machine invite --role "$role" | jget value |
        mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" "$@" >/dev/null
}
join m2 m1 controller --ingress
join m3 m2 controller
for i in $(seq 40); do
    n=$(mx m1 nca --json machines | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin)["items"] if m["state"]=="active"))' 2>/dev/null || echo 0)
    v=$(mx m1 nca --json cluster status | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["voter_ids"]))' 2>/dev/null || echo 0)
    [ "$n" = 3 ] && [ "$v" = 3 ] && break
    sleep 3
done
mx m1 nca --json machines | python3 -c 'import json,sys; print("machines:", [(m["address"], m["state"], m["role"], m["ingress"]) for m in json.load(sys.stdin)["items"]])'
mx m1 nca --json cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters:", len(s["voter_ids"]), "leader:", s["leader_id"])'
for m in m1 m2 m3; do mx $m sh -c 'df -hT /var/lib/nca /var/lib/docker | tail -2'; done
if mx m1 journalctl -u nca --no-pager | grep -q 'wg could not configure'; then
    echo "runner without WireGuard"
    exit 97
fi
