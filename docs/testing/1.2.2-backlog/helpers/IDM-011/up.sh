#!/usr/bin/env bash
# IDM-011 step 1: the fixture machines (m1 init later, m2 controller and ingress, m3 worker, m4 controller), registry and client,
# with the daemon installed on every machine and a configuration in which the cron pass runs every 30 s:
#   /etc/nca/config.json = {"cron_interval": {"secs": 30, "nanos": 0}}   (written before the first `nca install`, which keeps an existing file)
# Nothing is initialised: init.sh does that at a chosen second.
# Usage: LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. NCA_BIN=.. bash up.sh LOG_FILE
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE}")"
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
    printf '{"cron_interval": {"secs": 30, "nanos": 0}}\n' |
        mx "$machine" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat > /etc/nca/config.json; chmod 600 /etc/nca/config.json'
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
echo "machines installed with cron_interval 30 s; $(uptime)" >>"$OUTLOG"
