#!/usr/bin/env bash
# Totals per suite and result, failed and timed-out tests with log paths, the twenty slowest
# tests and the ignored tests grouped by reason.
#
#   summary.sh <out-dir>
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
[ $# -eq 1 ] || { sed -n '2,6p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
[ -d "$1" ] || { echo "summary: no such out-dir: $1" >&2; exit 2; }
exec "${NCA_CAMPAIGN_PYTHON:-python3}" "$HERE/summary.py" "$1"
