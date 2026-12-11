#!/usr/bin/env bash
# Imports the PASS / FAIL / NOTE lines of live script logs into the index.
#
#   import_live.sh <out-dir> [--commit <sha>] <log-file>...
#
# --commit: the commit the live run was made on (a log does not say; default "unknown").
# Logs are copied into <out-dir>/logs/live with credential-shaped strings redacted.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
. "$HERE/common.sh"
[ $# -ge 2 ] || { sed -n '2,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
OUT=$(abs_dir "$1")
shift
require_out_outside_repo "$OUT"
PY=${NCA_CAMPAIGN_PYTHON:-python3}
COMMIT_ARGS=()
if [ "$1" = --commit ]; then COMMIT_ARGS=(--commit "${2:?}"); shift 2; fi
[ $# -ge 1 ] || die "no log file given"
exec "$PY" "$HERE/import_live.py" --out "$OUT" --repo "$REPO" "${COMMIT_ARGS[@]}" "$@"
