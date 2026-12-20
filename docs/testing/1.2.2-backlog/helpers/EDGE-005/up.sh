#!/usr/bin/env bash
# EDGE-005: bring up a fresh cluster of EXACTLY ONE machine (m1 runs `nca init`; nothing joins it). The fixture's own
# `live enroll` makes four machines; this script sources the same fixture functions (as EDGE-006/up.sh does) and
# narrows the MACHINES array to m1 before `prepare`, so no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-edge005 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t12 NCA_BIN=binary bash up.sh LOG_FILE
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
    rm -rf "$LIVE_WORK"
    exit 0
fi

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    uptime
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
docker cp "$WORK/nca" "$(ctr m1):/usr/local/bin/nca"
mx m1 nca install >>"$LOG"
wait_until 60 "NCA socket on m1" mx m1 test -S /run/nca/nca.sock || exit 2
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
one_ready() {
    nca_on m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(len(d["voter_ids"])!=1)'
}
wait_until 60 "one voter" one_ready || { echo "cluster not ready" >>"$OUTLOG"; exit 2; }
echo "one machine, one voter; $(uptime)" >>"$OUTLOG"
