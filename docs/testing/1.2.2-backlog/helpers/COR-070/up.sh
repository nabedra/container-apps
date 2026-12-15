#!/usr/bin/env bash
# COR-070: bring up a fresh cluster of THREE Docker machines (m1 init, m2 and m3 controllers) with the
# given `nca init` flags. The fixture's own `live enroll` joins four machines and takes no init flags.
# Usage: LIVE_PREFIX=nca-bl-cor070 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t6 [NCA_BIN=binary] \
#        bash up.sh LOG_FILE [init flags...]      e.g.  bash up.sh up.log --pod-cidr 10.200.0.0/16 --machine-prefix 26
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [init flags...]}")"
shift
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))'
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); init flags: $*"
    echo "$(uptime)"
} >"$OUTLOG"
~/nca123/bin/live prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" "$@" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
wait_until 120 "three active machines" three_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "three machines active; $(uptime)" >>"$OUTLOG"
