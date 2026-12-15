#!/usr/bin/env bash
# REC-016: a fresh cluster of FIVE Docker machines: m1 (init), m2 and m3 controllers (3 voters), m4 and m5 workers.
# The fixture's own `live enroll` makes four, so this sources the fixture and sets MACHINES itself; no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-rec016 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 [NCA_BIN=binary] bash up.sh LOG_FILE
#        bash up.sh --clean      removes everything of the prefix, five machines included
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4 m5)
HERE_LIVE=$HERE

if [ "${1:-}" = --clean ]; then
    clean
    rm -rf "$WORK"
    exit 0
fi
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE | --clean}")"

five_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=5 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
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
join_machine m4 m1 worker
join_machine m5 m1 worker
wait_until 150 "five active machines" five_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "five machines active; $(uptime)" >>"$OUTLOG"
