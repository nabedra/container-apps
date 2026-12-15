#!/usr/bin/env bash
# SEC-023 live run. Usage: run.sh   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). The secret values live only in $LIVE_WORK/values-sec023.json.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec023} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/out
mkdir -p "$OUT"
for phase in setup stall swap remove restore reset sdk slowend control; do
	{ echo "# phase $phase, load average $(cut -d' ' -f1-3 /proc/loadavg)"; python3 "$HERE/check.py" "$phase"; echo "# exit $?"; } >"$OUT/$phase.log" 2>&1
done
# The values never reach the logs: stop if one did.
python3 "$HERE/check.py" leak-check
