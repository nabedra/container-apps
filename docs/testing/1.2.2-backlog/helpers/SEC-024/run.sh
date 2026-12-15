#!/usr/bin/env bash
# SEC-024 live run. Usage: run.sh   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). The secret values live only in $LIVE_WORK/values.json.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec024} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/out
rm -rf "$OUT"; mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
export VALUES_FILE=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}/values.json
python3 "$HERE/genvalues.py" "$VALUES_FILE" >"$OUT/values-shape.txt"
client() { { printf 'VALUES = %s\n' "$(cat "$VALUES_FILE")"; cat "$HERE/check.py"; } | "$LIVE" client m2 python3 - "$1"; }
uptime >"$OUT/uptime.txt"
client deploy >"$OUT/deploy.log" 2>&1; echo "exit $?" >>"$OUT/uptime.txt"
python3 "$HERE/hostcheck.py" containers >"$OUT/containers.log" 2>&1
client quiet >"$OUT/quiet.log" 2>&1; echo "exit $?" >>"$OUT/uptime.txt"
python3 "$HERE/hostcheck.py" search before-values-printed >"$OUT/search-before.log" 2>&1
client cron >"$OUT/cron.log" 2>&1; echo "exit $?" >>"$OUT/uptime.txt"
python3 "$HERE/hostcheck.py" search after-values-printed >"$OUT/search-after.log" 2>&1
python3 "$HERE/hostcheck.py" control >"$OUT/control.log" 2>&1
uptime >>"$OUT/uptime.txt"
# The values never reach the logs: stop if one did.
python3 "$HERE/hostcheck.py" leak-check
