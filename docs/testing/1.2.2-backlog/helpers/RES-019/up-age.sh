#!/usr/bin/env bash
# RES-019 section C: a fresh cluster of the `live` fixture (m1 init, m2 controller and ingress, m3 worker, m4 controller) whose
# daemons start with job_log_retention = 60 s in /etc/nca/config.json, written on every machine before `nca install` starts the
# daemon for the first time (`nca install` keeps a configuration file that exists). Like `live prepare` + `live enroll` otherwise.
# Usage: LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. NCA_BIN=.. bash up-age.sh LOG_FILE
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up-age.sh LOG_FILE}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:?} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    uptime
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    printf '{"job_log_retention": {"secs": 60, "nanos": 0}}\n' |
        mx "$machine" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat > /etc/nca/config.json; chmod 600 /etc/nca/config.json'
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller --ingress
join_machine m3 m2 worker
join_machine m4 m2 controller
wait_until 120 "four active machines" active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "four machines active; $(uptime)" >>"$OUTLOG"
