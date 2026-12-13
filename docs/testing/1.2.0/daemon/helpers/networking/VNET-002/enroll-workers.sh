#!/usr/bin/env bash
# Enroll a fresh owned fixture with one controller and three worker-role machines.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=../../shared/live.sh
source "$here/../../shared/live.sh"

[[ $LIVE_PREFIX == nca-v3check && $LIVE_SUBNET_PREFIX == 172.31.238 ]]
test ! -e "$KEY_FILE"
test -x "$NCA_BIN"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
for machine in "${MACHINES[@]}"; do
    if ! mx "$machine" test -x /usr/local/bin/nca ||
       [[ $(mx "$machine" sha256sum /usr/local/bin/nca | cut -d' ' -f1) != $(cut -d' ' -f1 "$WORK/candidate.sha256") ]]; then
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    fi
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "$machine NCA socket" mx "$machine" test -S /run/nca/nca.sock
done

nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" \
    --pod-cidr 100.64.0.0/10 --machine-prefix 24 |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
for machine in m2 m3 m4; do
    join_machine "$machine" m1 worker
done

active_worker_fixture() {
    nca_on m1 machines | python3 -c '
import json, sys
machines = {machine["address"]: machine for machine in json.load(sys.stdin)["items"]}
assert len(machines) == 4 and all(machine["state"] == "active" for machine in machines.values())
controller, *workers = [machines[address] for address in sys.argv[1:]]
assert controller["role"] == "controller"
assert all(worker["role"] == "worker" and not worker["raft_role"] and not worker["ingress"] for worker in workers)
' "$(ip_of m1):7400" "$(ip_of m2):7400" "$(ip_of m3):7400" "$(ip_of m4):7400" &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 1
}

wait_until 120 "active single-controller and three-worker fixture" active_worker_fixture
printf 'Enrolled %s with controller m1 and workers m2/m3/m4\n' "$LIVE_PREFIX"
