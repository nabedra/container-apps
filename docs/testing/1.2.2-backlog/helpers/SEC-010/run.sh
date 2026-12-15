#!/usr/bin/env bash
# SEC-010 live run: fixture (two clusters, one client), the check, then the check against the mutant.
#   LIVE_PREFIX=nca-bl-sec010 LIVE_SUBNET_PREFIX=172.31.249 LIVE_CLONE=t6 NCA_BIN=~/nca123/rel/nca-4d75c7d5 bash run.sh
# Needs passwordless nothing: iptables and tcpdump run inside the client container. The mutant is built with
#   ~/nca123/bin/mutant helpers/SEC-010/system-trust.patch ~/nca123/rel/mut-SEC-010 4d75c7d5
# and removed afterwards, with `live clean`.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec010} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-4d75c7d5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export OUT=${OUT:-$HERE/../../../../../.run/sec010/out}
if [ "${SKIP_SETUP:-}" != 1 ]; then
  ~/nca123/bin/live prepare >/dev/null && bash "$HERE/setup.sh" || exit 1
fi
python3 "$HERE/check.py" main
rc=$?
if [ -x "${MUT_BIN:-$HOME/nca123/rel/mut-SEC-010}" ]; then python3 "$HERE/check.py" mutant; echo "mutant check exit $? (1 = the check fails on the mutant, as it must)"; fi
exit $rc
