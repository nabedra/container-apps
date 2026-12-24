#!/usr/bin/env bash
# SEC-003: a fleet of seven idle machines (m1..m7, binary installed, nothing enrolled) and the fixture registry.
#   LIVE_PREFIX=nca-bl-sec003 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t4 NCA_BIN=$HOME/nca123/rel/nca-18e390aa bash up.sh LOG_FILE
#   bash up.sh --clean       removes everything of the prefix and $LIVE_WORK
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec003} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-18e390aa} FLEET_SIZE=${FLEET_SIZE:-7}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
if [ "${1:-}" = --clean ]; then
    bash "$FLEET" clean
    exit 0
fi
LOG=$(realpath -m "${1:?usage: up.sh LOG_FILE | --clean}")
bash "$FLEET" up "$LOG" || { tail -5 "$LOG"; exit 2; }
echo "fleet of $FLEET_SIZE up with $(basename "$NCA_BIN"); $(uptime)" >>"$LOG"
