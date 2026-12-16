#!/usr/bin/env bash
# SEC-041 live run. Usage: run.sh [OUT]   (the cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN as for `live`. Keys, tokens and backup copies stay in
# $LIVE_WORK/sec041 and ~/nca123/sec041-keep (outside the clone); `PHASES="clean cleankeep"` removes them.
# Other runs: PHASES="tools setup oldbk content" SEC041_CONTROL=old SEC041_BACKUPS=022 (old binary), PHASES=restore (no cluster up).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec041} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.245} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export SEC041_OUT=${1:-$HERE/out}
mkdir -p "$SEC041_OUT"
for phase in ${PHASES:-tools setup creds files control nonroot content replay keep sdk}; do
	echo "# phase $phase, load average $(cut -d' ' -f1-3 /proc/loadavg)" >"$SEC041_OUT/$phase.out"
	python3 "$HERE/check.py" $phase >>"$SEC041_OUT/$phase.out" 2>&1
	echo "# exit $?" >>"$SEC041_OUT/$phase.out"
	tail -n 12 "$SEC041_OUT/$phase.out"
done
