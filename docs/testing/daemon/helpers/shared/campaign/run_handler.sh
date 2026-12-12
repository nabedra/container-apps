#!/usr/bin/env bash
# Runs aws-handler/tests (the AWS handler against moto) with pytest, in the moto virtualenv.
#
#   run_handler.sh <out-dir> [--venv <dir>] [--pytest-path <dir>] [--list-only] [--timeout-secs S]
#
# One pytest process (about a minute); the rows come from its junit XML. --venv defaults to
# $NCA_HANDLER_VENV or /home/dev/nca110/tw-scripts/venv. That venv has moto and boto3 but not pytest:
# pass --pytest-path DIR, a directory made with `pip install --target DIR pytest`, or install pytest.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
. "$HERE/common.sh"

usage() { sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit "${1:-2}"; }
[ $# -ge 1 ] || usage
case "$1" in -h | --help) usage 0 ;; esac
OUT_ARG=$1
shift
CMDLINE=$(command_line "$0" "$OUT_ARG" "$@")
EXTRA=() LIST_ONLY=0 TIMEOUT=1800
while [ $# -gt 0 ]; do
	case "$1" in
	--venv) EXTRA+=(--venv "${2:?}"); shift 2 ;;
	--pytest-path) EXTRA+=(--pytest-path "${2:?}"); shift 2 ;;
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
ARGS=(handler-run --out "$OUT" --repo "$REPO" --timeout-secs "$TIMEOUT" --command-line "$CMDLINE")
[ "$LIST_ONLY" = 1 ] && ARGS+=(--list-only)
exec "$PY" "$HERE/py_campaign.py" "${ARGS[@]}" "${EXTRA[@]}"
