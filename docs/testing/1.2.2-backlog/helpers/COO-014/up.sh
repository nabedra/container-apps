#!/usr/bin/env bash
# COO-014: a live fleet of N machine containers (N = 7 for the simulated part, 5 for the live part), then m1 `nca init` and
# m2..mN joined as controllers, one at a time, each waited for. The daemon makes m1..m3 the 3 voters, m4 and m5 the 2 standbys
# (learners) and, with N = 7, m6 and m7 controllers outside the Raft group (the "members" of the record, as in SEC-009).
# The admin key goes only to $LIVE_WORK/api_key (mode 600), never to a log.
# Usage: LIVE_PREFIX=nca-bl-coo014 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t NCA_BIN=binary FLEET_SIZE=7 bash up.sh LOG_FILE
set -euo pipefail
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG=$(realpath -m "${1:?usage: up.sh LOG_FILE}")
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export FLEET_SIZE=${FLEET_SIZE:-7}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
bash "$SELF/../shared/fleet.sh" up "$LOG" >/dev/null 2>&1 || { tail -5 "$LOG"; echo "fleet up failed"; exit 2; }
umask 077
# The init output holds the admin key: it goes only to the key file.
mx m1 nca --json init --name "$LIVE_PREFIX" --advertise "$SUB.11:7400" | jget api_key >"$LIVE_WORK/api_key"
chmod 600 "$LIVE_WORK/api_key"
[ -s "$LIVE_WORK/api_key" ] || { echo "init gave no key" >>"$LOG"; exit 2; }
n=1
for i in $(seq 2 "$FLEET_SIZE"); do
  m=m$i
  mx m1 nca --json machine invite --role controller | jget value |
    mx "$m" nca --json join --peer "$SUB.11:7400" --token-stdin --advertise "$SUB.1$i:7400" >/dev/null
  n=$((n + 1))
  for t in $(seq 90); do
    # wait for: n machines active and, after the third, three voters (a promotion has to happen while the fleet is small)
    mx m1 nca --json machines | python3 -c '
import json,sys
n=int(sys.argv[1]); i=json.load(sys.stdin)["items"]
v=sum(m.get("raft_role") in ("leader","follower") for m in i); l=sum(m.get("raft_role")=="learner" for m in i)
want_v=min(n,3); want_l=min(max(n-3,0),2)
sys.exit(len(i)!=n or any(m["state"]!="active" for m in i) or v!=want_v or l!=want_l)' "$n" 2>/dev/null && break
    sleep 2
  done
done
mx m1 nca --json machines | python3 -c 'import json,sys; print("machines:", [(m["id"][-2:], m["state"], m["role"], m.get("raft_role")) for m in json.load(sys.stdin)["items"]])' >>"$LOG"
mx m1 nca --json cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("voters:", [v[-2:] for v in d["voter_ids"]], "leader", d.get("leader_id","")[-2:])' >>"$LOG"
echo "up done: $(uptime)" >>"$LOG"
