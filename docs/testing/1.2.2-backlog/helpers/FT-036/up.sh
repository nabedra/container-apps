#!/usr/bin/env bash
# FT-036: a fresh cluster of Docker machines: m1 (init), m2 and m3 controllers (3 voters), m4 and m5 workers (the two
# members) and, unless FT036_STANDBY=0, m6 joined last as a fourth controller (the cluster keeps three voters, so it is a
# standby: a learner). The fixture's own `live enroll` makes four, so this sources the fixture and sets MACHINES itself.
# Usage: LIVE_PREFIX=nca-bl-ft036 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t2 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh --clean      removes everything of the prefix, every machine included
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
if [ "${FT036_STANDBY:-1}" = 1 ]; then
    MACHINES=(m1 m2 m3 m4 m5 m6)
else
    MACHINES=(m1 m2 m3 m4 m5)
fi
HERE_LIVE=$HERE

if [ "${1:-}" = --clean ]; then
    clean
    rm -rf "$WORK"
    exit 0
fi
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE | --clean}")"

all_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=int(sys.argv[1]) or any(m["state"]!="active" for m in i))' "${#MACHINES[@]}" &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}
m6_is_standby() {
    mx m6 nca status --json | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["local"].get("role")!="standby")'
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
if [ "${FT036_STANDBY:-1}" = 1 ]; then
    join_machine m6 m1 controller
fi
wait_until 150 "all machines active" all_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
if [ "${FT036_STANDBY:-1}" = 1 ]; then
    wait_until 120 "m6 is a standby" m6_is_standby || { echo "m6 is not a standby" >>"$OUTLOG"; exit 2; }
fi
echo "${#MACHINES[@]} machines active; $(uptime)" >>"$OUTLOG"
