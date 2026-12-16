#!/usr/bin/env bash
# REC-026: bring up the machines of the record.
#   m1 (init), m2, m3 (joined controllers): the source cluster, three voters.
#   m4: a fresh machine, never enrolled; the backup is restored on it later.
# The fixture's own `live enroll` makes four machines in one cluster; this script sources the same fixture
# functions with a different layout, so no shared file changes. The admin key goes only to $LIVE_WORK/api_key.
# Usage: LIVE_PREFIX=nca-bl-rec026 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 NCA_BIN=binary bash up.sh LOG_FILE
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
MACHINES=(m1 m2 m3 m4)

if [ "${2:-}" = clean ]; then
    clean
    exit 0
fi

a_ready() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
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
join_machine m2 m1 controller
join_machine m3 m1 controller
wait_until 120 "three active machines, three voters" a_ready || { echo "source not ready" >>"$OUTLOG"; exit 2; }
echo "source: three active machines, three voters; m4 not enrolled; load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUTLOG"
