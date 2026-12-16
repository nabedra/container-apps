#!/usr/bin/env bash
# SEC-035 live run. Usage: run.sh OUT [PHASE...]   (the cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN as for `live`.
# Keys and tokens stay in $LIVE_WORK/sec035 (mode 0600), never in OUT.
# Main run:    run.sh OUT tools socket setup permitted tcp wtls wsock peer idle audit cleanup leave
# Control run: NCA_BIN=<mutant> on a fresh cluster:  run.sh OUT setup tcp
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec035} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t15}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export S35_OUT=$(realpath -m "${1:-$HERE/out}")
shift
mkdir -p "$S35_OUT"
echo "# load average at the start $(cut -d' ' -f1-3 /proc/loadavg)" >>"$S35_OUT/run.out"
python3 "$HERE/check.py" "$@" 2>&1 | tee -a "$S35_OUT/run.out" | tail -n 40
echo "# load average at the end $(cut -d' ' -f1-3 /proc/loadavg)" >>"$S35_OUT/run.out"
