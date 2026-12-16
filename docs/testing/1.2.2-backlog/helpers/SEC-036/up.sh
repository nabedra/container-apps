#!/usr/bin/env bash
# SEC-036: a fresh cluster of six machine containers.
#   m1 (init, controller), m2 (controller, ingress), m4 (controller), m6 (controller, removed by the check),
#   m3 (worker, stays), m5 (worker, removed by the check).
# The fixture's own `live enroll` makes four machines, so this sources the fixture and sets MACHINES itself.
# Usage: LIVE_PREFIX=nca-bl-sec036 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t4 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh --clean      removes everything of the prefix and the private store
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4 m5 m6)
HERE_LIVE=$HERE

if [ "${1:-}" = --clean ]; then
    clean
    for m in m5 m6; do docker rm -f "$(ctr "$m")" >/dev/null 2>&1; docker volume rm "$(ctr "$m")-docker" >/dev/null 2>&1; done
    rm -rf "$WORK"
    exit 0
fi
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE | --clean}")"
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
join_machine m2 m1 controller --ingress
join_machine m4 m2 controller
join_machine m6 m2 controller
join_machine m3 m2 worker
join_machine m5 m4 worker
six_active() {
    nca_on m1 machines |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != 6 or any(m["state"] != "active" for m in items))'
}
wait_until 180 "six active machines" six_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "six machines active; $(uptime)" >>"$OUTLOG"
nca_on m1 cluster status >>"$OUTLOG"
