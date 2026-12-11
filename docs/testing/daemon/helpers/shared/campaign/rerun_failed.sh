#!/usr/bin/env bash
# Runs each failed or timed-out test once more, alone, and records it as attempt 2.
#
#   rerun_failed.sh <out-dir> [--only <regex>] [--timeout-secs S] [--heavy-timeout-secs S]
#
# Covers the daemon, SDK and handler rows of the out-dir (live rows cannot be rerun). A test whose
# latest row is already attempt 2 is refused: there is no attempt 3. Exit status 4 when anything
# was refused. Nothing else of the campaign may be running (the rerun does not check).
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
. "$HERE/common.sh"

[ $# -ge 1 ] || { sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
case "$1" in -h | --help) sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;; esac
OUT_ARG=$1
shift
ONLY="" TIMEOUT=1800 HEAVY_TIMEOUT=3600
CMDLINE=$(command_line "$0" "$OUT_ARG" "$@")
while [ $# -gt 0 ]; do
	case "$1" in
	--only) ONLY=${2:?}; shift 2 ;;
	--timeout-secs) TIMEOUT=${2:?}; shift 2 ;;
	--heavy-timeout-secs) HEAVY_TIMEOUT=${2:?}; shift 2 ;;
	*) die "unknown argument: $1" ;;
	esac
done
OUT=$(cd "$OUT_ARG" 2>/dev/null && pwd) || die "no such out-dir: $OUT_ARG"
require_disk "$OUT"
require_clean_tree
PY=${NCA_CAMPAIGN_PYTHON:-python3}
COMMON=(--out "$OUT" --repo "$REPO" --timeout-secs "$TIMEOUT" --heavy-timeout-secs "$HEAVY_TIMEOUT" --command-line "$CMDLINE")
[ -n "$ONLY" ] && COMMON+=(--only "$ONLY")

rc=0
if [ -f "$OUT/plan-daemon.tsv" ]; then
	"$PY" "$HERE/daemon_campaign.py" rerun "${COMMON[@]}" || rc=$?
fi
if [ "$rc" -ne 0 ] && [ "$rc" -ne 4 ]; then exit "$rc"; fi
rc2=0
"$PY" "$HERE/py_campaign.py" rerun "${COMMON[@]}" || rc2=$?
if [ "$rc2" -ne 0 ] && [ "$rc2" -ne 4 ]; then exit "$rc2"; fi
if [ "$rc" -eq 4 ] || [ "$rc2" -eq 4 ]; then exit 4; fi
exit 0
