#!/usr/bin/env bash
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/FT-026/up.sh: `nca setup` for `nca install` and `nca init`.
# FT-026: a fresh cluster of FIVE Docker machines. m1 (init), m2 and m3 are controllers and the three voters. m4 and m5
# are workers (members); m4 joins with --ingress. Both members get the machine label ft026=member, which the app's
# `requires` uses to keep its pods off the voters. The fixture's own `live enroll` makes four machines, so this sources
# the fixture and sets MACHINES itself; no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-ft026 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 [NCA_BIN=binary] bash up.sh LOG_FILE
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
install -m 755 "$NCA_BIN" "$WORK/nca"  # the ingress runs as a user of its own
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 setup --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
join_machine m4 m1 worker --ingress
join_machine m5 m1 worker
wait_until 150 "five active machines" five_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
for m in 4 5; do
    nca_on m1 machine label "000000000000000$m" ft026=member >>"$OUTLOG" 2>&1
done
echo "five machines active; $(uptime)" >>"$OUTLOG"
nca_on m1 machines | python3 -c 'import json,sys
for m in json.load(sys.stdin)["items"]:
    print(m["id"], m["state"], m["role"], "ingress", m.get("ingress"), m.get("labels"))' >>"$OUTLOG"
