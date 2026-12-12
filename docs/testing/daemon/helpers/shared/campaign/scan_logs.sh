#!/usr/bin/env bash
# Lists credential-shaped strings in the logs of a campaign, by file (never prints a value).
#
#   scan_logs.sh <out-dir | dir | file>... [--no-info]
#
# Exit status 1 when a `secret` hit exists. See README.md ("What a log can contain").
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
[ $# -ge 1 ] || { sed -n '2,7p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
exec "${NCA_CAMPAIGN_PYTHON:-python3}" "$HERE/scan_logs.py" "$@"
