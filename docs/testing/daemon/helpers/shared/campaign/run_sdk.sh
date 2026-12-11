#!/usr/bin/env bash
# Runs the Python SDK's in-process tests (sdk/python/tests, not tests/live), once per interpreter.
#
#   run_sdk.sh <out-dir> [--python <interpreter>]... [--slow] [--mypy <exe>] [--pythons <a:b>]
#              [--old-python <exe>] [--only <regex>] [--resume] [--list-only] [--timeout-secs S]
#
# --slow sets NCA_SLOW=1 (tests that wait 30 s or 45 s for real; rows get full=1, like --full of the daemon
# runner), --mypy NCA_MYPY, --pythons NCA_PYTHONS (more interpreters for the wheel install checks),
# --old-python NCA_OLD_PYTHON: the SDK tests skip without them, and the skip reason says which.
# --only: regular expression on the test file's name without .py (for example '^test_gap_b$').
#
# One process per test file and interpreter (the suite is fast); one results.tsv row per test id,
# with the interpreter's version in the `variant` column. Default interpreter: python3 on PATH.
# The tests import the package from sdk/python/src unless one is installed in the interpreter:
# use interpreters without nabedra_container_apps installed (the log says which copy ran).
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
. "$HERE/common.sh"

usage() { sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit "${1:-2}"; }
[ $# -ge 1 ] || usage
case "$1" in -h | --help) usage 0 ;; esac
OUT_ARG=$1
shift
CMDLINE=$(command_line "$0" "$OUT_ARG" "$@")
PYS=() RESUME=0 LIST_ONLY=0 TIMEOUT=1800
while [ $# -gt 0 ]; do
	case "$1" in
	--python) PYS+=(--python "${2:?--python needs an interpreter}"); shift 2 ;;
	--slow) PYS+=(--slow); shift ;;
	--mypy) PYS+=(--mypy "${2:?}"); shift 2 ;;
	--pythons) PYS+=(--pythons "${2:?}"); shift 2 ;;
	--old-python) PYS+=(--old-python "${2:?}"); shift 2 ;;
	--only) PYS+=(--only "${2:?}"); shift 2 ;;
	--resume) RESUME=1; shift ;;
	--list-only) LIST_ONLY=1; shift ;;
	--timeout-secs) TIMEOUT=${2:?}; shift 2 ;;
	-h | --help) usage 0 ;;
	*) echo "unknown argument: $1" >&2; usage ;;
	esac
done
OUT=$(abs_dir "$OUT_ARG")
require_out_outside_repo "$OUT"
require_disk "$OUT"
[ "$LIST_ONLY" = 1 ] || require_clean_tree
PY=${NCA_CAMPAIGN_PYTHON:-python3}
"$PY" "$HERE/campaign_lib.py" init --out "$OUT" --repo "$REPO" --command "$CMDLINE"
ARGS=(sdk-run --out "$OUT" --repo "$REPO" --timeout-secs "$TIMEOUT" --command-line "$CMDLINE")
[ "$RESUME" = 1 ] && ARGS+=(--resume)
[ "$LIST_ONLY" = 1 ] && ARGS+=(--list-only)
exec "$PY" "$HERE/py_campaign.py" "${ARGS[@]}" "${PYS[@]}"
