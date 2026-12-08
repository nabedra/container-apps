#!/usr/bin/env bash
# A single campaign comprises two sequential, independently provisioned subfixtures.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${SEC047_CAMPAIGN:?Set SEC047_CAMPAIGN to a new directory}"
: "${NCA_BIN:?Set NCA_BIN to a frozen Linux candidate}"
[[ ! -e $SEC047_CAMPAIGN ]] || exit 2
mkdir -p "$SEC047_CAMPAIGN"
SEC047_CAMPAIGN=$(cd "$SEC047_CAMPAIGN" && pwd)
result=0
SEC047_SCENARIO=isolated SEC047_ARTIFACTS="$SEC047_CAMPAIGN/isolated" bash "$HERE/run.sh" || result=1
# run.sh tears down its unique fixture before returning, including on failure.
SEC047_SCENARIO=connected SEC047_ARTIFACTS="$SEC047_CAMPAIGN/connected" bash "$HERE/run.sh" || result=1
exit "$result"
