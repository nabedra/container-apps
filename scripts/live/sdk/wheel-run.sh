#!/usr/bin/env bash
# wheel-run.sh VERSION [unittest arguments]: PYCMP-004, PYCMP-005 and PYCMP-008 on a real cluster.
# Swaps the client container for python:VERSION-slim-trixie, builds the SDK wheel (from a copy of sdk/python),
# installs it into a fresh venv (nothing on PYTHONPATH) and runs the live tests with that interpreter, so what
# runs is the installed package. Default tests: the connection, compatibility and declaration tests; pass
# unittest arguments (module or class names, from /sdk) to run others.
#
#     scripts/live/sdk/wheel-run.sh 3.12
#     scripts/live/sdk/wheel-run.sh 3.14 tests.live.test_gap_a_live
#
# Output goes to the terminal and to $W2_WORK/wheel-<VERSION>-<time>.log.
set -uo pipefail
# shellcheck source=scripts/live/sdk/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
version=${1:?usage: wheel-run.sh VERSION [unittest arguments]}
shift
[ "$#" -gt 0 ] || set -- -v tests.live.test_connect tests.live.test_gap_a_live.TestCompatibilityLive tests.live.test_gap_a_live.TestRawAndTypedLive tests.live.test_gap_a_live.TestDeclarationsLive
out=$WORK/wheel-$version-$(date +%H%M%S).log
"$SDKH/client.sh" "python:${version}-slim-trixie" || exit 1
c=$(ctr client)
{
	docker exec "$c" sh -c 'rm -rf /tmp/src /tmp/wheel /tmp/venv && cp -r /sdk /tmp/src && pip wheel --quiet --no-deps -w /tmp/wheel /tmp/src' || exit 1
	docker exec "$c" sh -c 'python -m venv /tmp/venv && /tmp/venv/bin/pip install --quiet /tmp/wheel/*.whl' || exit 1
	docker exec "$c" sh -c 'cd /tmp && /tmp/venv/bin/python -c "import sys, nabedra_container_apps as n; print(sys.version.split()[0], n.__file__, n.__version__)"'
	grep -v '^PYTHONPATH=' "$ENV_FILE" >"$WORK/wheel.env"
	chmod 600 "$WORK/wheel.env"
	docker exec --env-file "$WORK/wheel.env" -w /sdk "$c" timeout "${LIVE_TIMEOUT:-2400}" /tmp/venv/bin/python -m unittest "$@"
} 2>&1 | tee "$out"
status=${PIPESTATUS[0]}
rm -f "$WORK/wheel.env"
echo "log: $out" >&2
exit "$status"
