#!/usr/bin/env bash
# SEC-303 mode A completion: `live enroll` with another join order, so that the controller that handler runs go to when
# m1 is drained is a machine without ingress. Order: m1 (init, ingress), m4 (controller, no ingress), m2 (controller,
# ingress), m3 (worker). Machine ids follow the join order, `scheduler::handler_rule::place` takes the first controller of
# the list (by id) on equal room, and a drain of m1 leaves two controllers: m4 (id 2) then m2 (id 3).
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, NCA_BIN as for `live`; run after `live prepare`.
set -euo pipefail
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
# shellcheck disable=SC1091
source "$HOME/nca123/$LIVE_CLONE/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
test -x "$NCA_BIN"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
"$WORK/nca" --version
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
nca_on m1 cluster status >"$WORK/initial-cluster.json"
python3 "$HERE/lj.py" len voter_ids <"$WORK/initial-cluster.json" | grep -qx 1
join_machine m4 m1 controller
join_machine m2 m1 controller --ingress
join_machine m3 m1 worker
wait_until 120 "four active machines" active
printf 'Enrolled %s: controllers m1 (ingress), m4, m2 (ingress), worker m3, in that join order\n' "$LIVE_PREFIX"
