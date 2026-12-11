#!/usr/bin/env bash
# run-tests.sh [unittest arguments]: run the SDK live tests in the client container of up.sh, with
# the environment file it wrote. Default: every file of sdk/python/tests/live (discover).
#
#     scripts/live/sdk/run-tests.sh                                   all live tests
#     scripts/live/sdk/run-tests.sh -v tests.live.test_gap_b_live     one module
#     scripts/live/sdk/run-tests.sh -v tests.live.test_gap_a_live.TestEndpointsLive.test_pycor_024_...
#
# Output goes to the terminal and to $W2_WORK/tests-<time>.log. LIVE_TIMEOUT (seconds, default 3000).
set -uo pipefail
# shellcheck source=scripts/live/sdk/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
[ -s "$ENV_FILE" ] || { echo "run-tests.sh: no $ENV_FILE; run up.sh first" >&2; exit 2; }
[ "$#" -gt 0 ] || set -- discover -v -s tests/live -t .
out=$WORK/tests-$(date +%H%M%S).log
docker exec --env-file "$ENV_FILE" -w /sdk "$(ctr client)" timeout "${LIVE_TIMEOUT:-3000}" python3 -m unittest "$@" 2>&1 | tee "$out"
status=${PIPESTATUS[0]}
echo "log: $out" >&2
exit "$status"
