#!/usr/bin/env bash
# EDGE-001: bring up a fresh cluster of ONE Docker machine: `nca init` and nothing else, no join.
# The fixture's own `live enroll` makes four machines (m1 init, m2 and m4 controllers, m3 a worker). This script
# sources the same fixture functions and narrows the MACHINES array to m1 before `prepare`, so only m1, the
# client container and the registry exist; no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-edge001 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t4 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean      removes the machine, client, registry and network.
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
MACHINES=(m1)

if [ "${2:-}" = clean ]; then
    clean
    exit 0
fi

one_voter() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=1 or i[0]["state"]!="active")' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 1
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
wait_until 60 "one active machine, one voter" one_voter || { echo "machine not active" >>"$OUTLOG"; exit 2; }
echo "one machine active, one voter; $(uptime)" >>"$OUTLOG"
