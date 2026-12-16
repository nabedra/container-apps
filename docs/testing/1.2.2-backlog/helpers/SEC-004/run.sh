#!/usr/bin/env bash
# SEC-004 live run: fixture (two clusters, one joiner), the check, then the check against the mutant.
#   LIVE_PREFIX=nca-bl-sec004 LIVE_SUBNET_PREFIX=172.31.249 LIVE_CLONE=t6 NCA_BIN=~/nca123/rel/nca-e7c08286 bash run.sh
# The mutant is built with
#   ~/nca123/bin/mutant helpers/SEC-004/accept-any.patch ~/nca123/rel/mut-SEC-004 e7c08286
# and removed afterwards, with `live clean` (and the joiner m5, which `live clean` does not know).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-e7c08286}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export OUT=${OUT:-$HERE/../../../../../.run/sec004/out}
if [ "${SKIP_SETUP:-}" != 1 ]; then
  ~/nca123/bin/live prepare >/dev/null && bash "$HERE/setup.sh" || exit 1
fi
python3 "$HERE/check.py" main
rc=$?
if [ -x "${MUT_BIN:-$HOME/nca123/rel/mut-SEC-004}" ]; then python3 "$HERE/check.py" mutant; echo "mutant check exit $? (0 = the check fails on all four cases, as it must)"; fi
exit $rc
