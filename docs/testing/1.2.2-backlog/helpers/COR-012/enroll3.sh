#!/usr/bin/env bash
# Enrol m1 (init), m2 (controller, ingress), m3 (controller) on a cluster made by `live prepare`; m4 of the fixture stays an
# idle container that is not enrolled. Waits for 3 active machines and 3 voters (a joining controller is a learner first).
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN as for `live`. Prints only ids, roles, states and addresses.
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor012} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
source ~/nca123/$LIVE_CLONE/docs/testing/1.2.0/daemon/helpers/shared/live.sh
set +e
set -u
three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != 3 or any(m["state"] != "active" for m in items))'
}
three_active_voters() {
    three_active && nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}
test -x "$NCA_BIN"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
"$WORK/nca" --version
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
for machine in m1 m2 m3; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 1
done
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
join_machine m2 m1 controller --ingress
join_machine m3 m2 controller
wait_until 180 "three active machines and three voters" three_active_voters || exit 1
nca_on m1 machines | python3 -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["address"]) for m in json.load(sys.stdin)["items"]]'
echo "enrolled 3"
