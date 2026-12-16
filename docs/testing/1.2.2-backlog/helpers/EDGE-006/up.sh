#!/usr/bin/env bash
# EDGE-006: bring up a fresh cluster of EXACTLY FIVE Docker machines, all controllers: m1 runs `nca init`,
# m2..m5 join as controllers one after the other (the fixture's own `live enroll` makes four machines with one
# worker; this script sources the same fixture functions and widens the MACHINES array before `prepare`, so no
# shared file changes). Expected: three voters (m1, m2, m3) and two standbys (m4, m5).
# Usage: LIVE_PREFIX=nca-bl-edge006 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 NCA_BIN=binary bash up.sh LOG_FILE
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
MACHINES=(m1 m2 m3 m4 m5)

if [ "${2:-}" = clean ]; then
    clean
    exit 0
fi

five_ready() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=5 or any(m["state"]!="active" for m in i) or sum(m["raft_role"] in ("leader","follower") for m in i)!=3 or sum(m["raft_role"]=="learner" for m in i)!=2)'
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
for machine in m2 m3 m4 m5; do
    join_machine "$machine" m1 controller >>"$OUTLOG" 2>&1 || { echo "join of $machine failed" >>"$OUTLOG"; exit 2; }
done
wait_until 180 "five active controllers, three voters, two standbys" five_ready || { echo "cluster not ready" >>"$OUTLOG"; exit 2; }
echo "five machines active, 3 voters and 2 standbys; $(uptime)" >>"$OUTLOG"
