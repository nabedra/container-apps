#!/usr/bin/env bash
# IDM-003: bring up a fresh cluster of N Docker machines (N = 5 or 3, default 5), all controllers: m1 runs `nca init`,
# m2..mN join as controllers one after the other. With N = 5 the cluster has three voters (m1 m2 m3) and two standbys
# (m4 m5); with N = 3 it has three voters and no standby. The fixture functions are those of `live enroll`
# (docs/testing/1.2.0/daemon/helpers/shared/live.sh); only the machine list is widened or narrowed.
# Usage: LIVE_PREFIX=nca-bl-idm003 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t11 NCA_BIN=binary [N=5] bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean      removes the machines, client, registry and network.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
N=${N:-5}
MACHINES=()
for ((i = 1; i <= N; i++)); do MACHINES+=("m$i"); done
WANT_LEARNERS=$((N - 3))

if [ "${2:-}" = clean ]; then
    clean
    exit 0
fi

ready() {
    nca_on m1 machines | python3 -c 'import json,sys; n=int(sys.argv[1]); w=int(sys.argv[2]); i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=n or any(m["state"]!="active" for m in i) or sum(m["raft_role"] in ("leader","follower") for m in i)!=3 or sum(m["raft_role"]=="learner" for m in i)!=w)' "$N" "$WANT_LEARNERS"
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
for machine in "${MACHINES[@]:1}"; do
    join_machine "$machine" m1 controller >>"$OUTLOG" 2>&1 || { echo "join of $machine failed" >>"$OUTLOG"; exit 2; }
done
wait_until 180 "$N active controllers, three voters, $WANT_LEARNERS standbys" ready || { echo "cluster not ready" >>"$OUTLOG"; exit 2; }
echo "$N machines active, 3 voters and $WANT_LEARNERS standbys; $(uptime)" >>"$OUTLOG"
