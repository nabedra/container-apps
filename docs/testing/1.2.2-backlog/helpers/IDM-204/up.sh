#!/usr/bin/env bash
# IDM-204: the live fixture with a fifth machine, m5, that is installed and idle (the joiner for the "worker enrolled
# earlier" cases). Controllers m1, m2, m4 and worker m3 are enrolled as by `live enroll`; m5 is left installed and idle.
#   LIVE_PREFIX=nca-bl-idm204 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t11 NCA_BIN=<binary> bash up.sh up|clean
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:?NCA_BIN} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4 m5)
UPLOG="$LIVE_WORK.up.log"
case ${1:-} in
up)
    prepare >>"$UPLOG" 2>&1 || { echo "prepare failed"; tail -5 "$LOG"; exit 2; }
    enroll >>"$UPLOG" 2>&1 || { echo "enroll failed"; tail -5 "$LOG"; exit 2; }
    nca_on m1 machines | python3 -c 'import json,sys; print("machines:", [(m["id"],m["state"]) for m in json.load(sys.stdin)["items"]])'
    ;;
clean)
    clean
    rm -rf "$LIVE_WORK" "$UPLOG"
    ;;
esac
