#!/usr/bin/env bash
# SEC-005 live run. Usage: run.sh [OUT]
#   export LIVE_PREFIX=nca-bl-sec005 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t12 NCA_BIN=/home/dev/nca123/rel/nca-e7c08286
#   bash up.sh LOG        (five machines, m1 initialised; the joins are made by check.py through its recording point)
#   bash run.sh OUT       (check.py all: every phase; keys, tokens and captures stay in $LIVE_WORK/sec005-private and are removed by
#                          the last phase)
# For the negative control: the same two commands with NCA_BIN set to a build of vault-key-in-worker-answer.patch.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export SEC005_OUT=${1:-$HERE/out}
mkdir -p "$SEC005_OUT"
echo "# load average at the start $(cut -d' ' -f1-3 /proc/loadavg)" >"$SEC005_OUT/run.log"
python3 "$HERE/check.py" all >>"$SEC005_OUT/run.log" 2>&1
echo "# check.py exit $?; load average at the end $(cut -d' ' -f1-3 /proc/loadavg)" >>"$SEC005_OUT/run.log"
grep -c '^HOLDS' "$SEC005_OUT/run.log" | sed 's/^/HOLDS lines: /'
grep -c '^FAILS' "$SEC005_OUT/run.log" | sed 's/^/FAILS lines: /'
grep '^FAILS' "$SEC005_OUT/run.log" | cut -c1-220
