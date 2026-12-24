#!/usr/bin/env bash
# COR-018: a live fleet of five machine containers (m1..m5, nothing enrolled), then m1 `nca init` with a pod CIDR that
# holds EXACTLY 4 machine blocks (100.64.0.0/22, machine prefix 24), m2 and m3 joined as controllers (three voters).
# m4 and m5 stay installed and idle: run.py joins them (m4 per seed, m5 once). The admin key goes only to
# $LIVE_WORK/api_key (mode 600), never to a log.
# Usage: LIVE_PREFIX=nca-bl-cor018 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t11 NCA_BIN=binary bash up.sh LOG_FILE
set -euo pipefail
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG=$(realpath -m "${1:?usage: up.sh LOG_FILE}")
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export FLEET_SIZE=5
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
bash "$SELF/../shared/fleet.sh" up "$LOG" >/dev/null 2>&1 || { tail -5 "$LOG"; echo "fleet up failed"; exit 2; }
umask 077
# The init output holds the admin key: it goes only to the key file.
mx m1 nca --json init --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" --pod-cidr 100.64.0.0/22 --machine-prefix 24 |
  jget api_key >"$LIVE_WORK/api_key"
chmod 600 "$LIVE_WORK/api_key"
[ -s "$LIVE_WORK/api_key" ] || { echo "init gave no key" >>"$LOG"; exit 2; }
join() { # machine peer role
  local m=$1 p=$2 role=$3
  mx "$p" nca --json machine invite --role "$role" | jget value |
    mx "$m" nca --json join --peer "$SUB.1${p#m}:7400" --token-stdin --advertise "$SUB.1${m#m}:7400" >/dev/null
}
join m2 m1 controller
join m3 m2 controller
for i in $(seq 60); do
  mx m1 nca --json machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' 2>/dev/null &&
    mx m1 nca --json cluster status | python3 -c 'import json,sys; sys.exit(len(json.load(sys.stdin)["voter_ids"])!=3)' 2>/dev/null && break
  sleep 3
done
mx m1 nca --json machines | python3 -c 'import json,sys; print("machines:", [(m["id"][-2:], m["state"], m["role"], m.get("raft_role"), m.get("block")) for m in json.load(sys.stdin)["items"]])'
mx m1 nca --json cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("voters:", [v[-2:] for v in d["voter_ids"]], "leader", d.get("leader_id","")[-2:])'
echo "up done: $(uptime)" >>"$LOG"
