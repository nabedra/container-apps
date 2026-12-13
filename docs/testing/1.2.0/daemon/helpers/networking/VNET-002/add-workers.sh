#!/usr/bin/env bash
# Add two worker-only machines to the owned nca-v3check fixture.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=../../shared/live.sh
source "$here/../../shared/live.sh"

[[ $LIVE_PREFIX == nca-v3check && $LIVE_SUBNET_PREFIX == 172.31.238 ]]
test -x "$WORK/nca"

active_worker() {
    nca_on m2 machines | python3 -c '
import json, sys
address = sys.argv[1]
workers = [machine for machine in json.load(sys.stdin)["items"] if machine["address"] == address]
if not workers:
    sys.exit(1)
worker, = workers
if worker["role"] != "worker" or worker["raft_role"] or worker["ingress"]:
    raise SystemExit("fixture host carries unexpected authority")
if worker["state"] != "active":
    sys.exit(1)
print(worker["id"])
' "$(ip_of "$1"):7400"
}

for worker in m5 m6; do
    if id=$(active_worker "$worker"); then
        printf 'Active worker %s %s\n' "$worker" "$id"
        continue
    fi
    if docker container inspect "$(ctr "$worker")" >/dev/null 2>&1; then
        docker start "$(ctr "$worker")" >/dev/null
        wait_until 45 "$worker systemd boot" mx "$worker" systemctl is-active --quiet multi-user.target
    else
        MACHINES=("$worker")
        start_machines
    fi
    wait_until 60 "$worker inner Docker" inner_docker_up "$worker"
    if id=$(active_worker "$worker"); then
        printf 'Active worker %s %s\n' "$worker" "$id"
        continue
    fi
    config=$(mx "$worker" cat /etc/docker/daemon.json |
        python3 -c 'import json,sys; conf=json.load(sys.stdin); conf["insecure-registries"] = [sys.argv[1]]; print(json.dumps(conf))' "$REGISTRY")
    printf '%s\n' "$config" | mx "$worker" sh -ec 'cat > /etc/docker/daemon.json'
    mx "$worker" systemctl restart docker
    wait_until 60 "$worker inner Docker after registry configuration" inner_docker_up "$worker"
    mx "$worker" docker pull "$REGISTRY/live/busybox:stable" >>"$LOG" 2>&1
    mx "$worker" docker pull "$REGISTRY/live/python:3.11" >>"$LOG" 2>&1
    docker cp "$WORK/nca" "$(ctr "$worker"):/usr/local/bin/nca"
    mx "$worker" nca install >>"$LOG"
    wait_until 60 "$worker NCA socket" mx "$worker" test -S /run/nca/nca.sock
    join_machine "$worker" m2 worker
    wait_until 100 "$worker active enrollment" active_worker "$worker"
    printf 'Active worker %s %s\n' "$worker" "$(active_worker "$worker")"
done

nca_on m2 cluster status | python3 -c '
import json,sys
status=json.load(sys.stdin)
assert status["quorum_available"] and len(status["voter_ids"])==3 and status["machine_count"]==6
'
nca_on m2 machines | python3 -c '
import json,sys
machines=json.load(sys.stdin)["items"]
assert len(machines)==6 and all(machine["state"]=="active" for machine in machines)
print("Six active fixture hosts and a three-voter quorum")
'
