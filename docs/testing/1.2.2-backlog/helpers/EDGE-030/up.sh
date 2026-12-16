#!/usr/bin/env bash
# EDGE-030: bring up the machines of the record.
#   m1 (init), m2, m3 (joined controllers): cluster A, three voters.
#   m4: cluster B, one machine, `nca init` and nothing else.
#   m5: a fresh machine, not enrolled anywhere (later restored from B's backup once B is shut down).
# The fixture's own `live enroll` makes four machines in one cluster; this script sources the same fixture
# functions with a different MACHINES array, so no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-edge030 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=binary bash up.sh LOG_FILE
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

a_ready() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}
b_ready() {
    nca_on m4 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=1 or i[0]["state"]!="active")'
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
nca_on m1 init --name "$LIVE_PREFIX-a" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init of A gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
nca_on m4 init --name "$LIVE_PREFIX-b" --advertise "$(ip_of m4):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$WORK/b_key"
[ -s "$WORK/b_key" ] || { echo "init of B gave no key" >>"$OUTLOG"; exit 2; }
wait_until 120 "A: three active machines, three voters" a_ready || { echo "A not ready" >>"$OUTLOG"; exit 2; }
wait_until 60 "B: one active machine" b_ready || { echo "B not ready" >>"$OUTLOG"; exit 2; }
echo "A three active machines, three voters; B one machine; m5 unenrolled; $(uptime)" >>"$OUTLOG"
