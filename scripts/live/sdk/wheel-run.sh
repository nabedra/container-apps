#!/usr/bin/env bash
# wheel-run.sh VERSION [unittest arguments]: PYCMP-008 (and the installed-package runs of the launch set) on a real cluster.
# Swaps the client container for python:VERSION-slim-trixie, then (1) pkgcheck.py builds the wheel and the sdist, installs
# each into a fresh venv and compares them; (2) the live tests run once from the installed wheel and once from the installed
# sdist (nothing on PYTHONPATH, cwd /sdk whose src layout hides the source). Default tests: the launch set's quick ones;
# pass unittest arguments to run others.
#
#     scripts/live/sdk/wheel-run.sh 3.12
#     scripts/live/sdk/wheel-run.sh 3.14 tests.live.test_connect
#
# Output goes to the terminal and to $W2_WORK/wheel-<VERSION>-<time>.log.
set -uo pipefail
# shellcheck source=scripts/live/sdk/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
version=${1:?usage: wheel-run.sh VERSION [unittest arguments]}
shift
[ "$#" -gt 0 ] || set -- -v tests.live.test_connect tests.live.test_gap_a_live.TestCompatibilityLive \
	tests.live.test_gap_a_live.TestEndpointsLive.test_pycor_024_a_process_with_an_empty_environment_connects_with_the_key_alone_for_an_admin_and_a_read_key \
	tests.live.test_launch_live.TestTlsRefusal001 tests.live.test_launch_live.TestErrorCodes002.test_pycmp_002_unauthenticated_forbidden_not_found_conflict_and_invalid_on_a_real_cluster
out=$WORK/wheel-$version-$(date +%H%M%S).log
"$SDKH/client.sh" "python:${version}-slim-trixie" || exit 1
c=$(ctr client)
grep -v '^PYTHONPATH=' "$ENV_FILE" >"$WORK/wheel.env"
chmod 600 "$WORK/wheel.env"
{
	status=0
	docker exec "$c" sh -c 'rm -rf /tmp/src && cp -r /sdk /tmp/src && rm -rf /tmp/src/tests' || exit 1
	docker exec --env-file "$WORK/wheel.env" "$c" python3 /harness/pkgcheck.py /tmp/src /tmp/dist /tmp/pkg || status=1
	for kind in wheel sdist; do
		echo "=== live tests from the installed $kind (python $version)"
		docker exec --env-file "$WORK/wheel.env" -w /sdk "$c" timeout "${LIVE_TIMEOUT:-1500}" "/tmp/pkg/venv-$kind/bin/python" -c "import nabedra_container_apps as n; print('importing from', n.__file__)"
		docker exec --env-file "$WORK/wheel.env" -w /sdk "$c" timeout "${LIVE_TIMEOUT:-1500}" "/tmp/pkg/venv-$kind/bin/python" -m unittest "$@" || status=1
	done
	exit $status
} 2>&1 | tee "$out"
status=${PIPESTATUS[0]}
rm -f "$WORK/wheel.env"
echo "log: $out" >&2
exit "$status"
