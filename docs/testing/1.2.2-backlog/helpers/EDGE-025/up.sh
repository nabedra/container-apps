#!/usr/bin/env bash
# EDGE-025: a fixture of 4 machines (the fixture's `prepare`), `nca` installed on each, and a cluster of EXACTLY ONE machine
# (m1 runs `nca init`; nothing joins it). `up.sh LOG_FILE grow` then joins m2 (controller, ingress), m3 (worker) and m4
# (controller) the way the fixture's own `enroll` does, giving 3 controllers and a worker. `up.sh LOG_FILE clean` removes it.
# Usage: LIVE_PREFIX=nca-bl-edge025 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3 NCA_BIN=binary bash up.sh LOG_FILE [grow|clean]
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [grow|clean]}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE

if [ "${2:-}" = clean ]; then
    clean
    rm -rf "$LIVE_WORK"
    exit 0
fi

if [ "${2:-}" = grow ]; then
    {
        echo "grow: $(uptime)"
        join_machine m2 m1 controller --ingress
        join_machine m3 m2 worker
        join_machine m4 m2 controller
    } >>"$LOG" 2>&1
    wait_until 180 "four active machines" active || { echo "cluster did not grow" >>"$OUTLOG"; exit 2; }
    echo "three controllers and a worker; $(uptime)" >>"$OUTLOG"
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
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
one_ready() {
    nca_on m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(len(d["voter_ids"])!=1)'
}
wait_until 60 "one voter" one_ready || { echo "cluster not ready" >>"$OUTLOG"; exit 2; }
echo "one machine in the cluster, one voter; $(uptime)" >>"$OUTLOG"
