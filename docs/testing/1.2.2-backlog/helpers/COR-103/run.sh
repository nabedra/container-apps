#!/usr/bin/env bash
# COR-103 live run. Usage: run.sh OUT_DIR [LABEL]
# The cluster must be up: LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE exported, `live prepare && live enroll` done.
# Exits non-zero when a required check fails. Writes only below OUT_DIR; no key is printed or stored.
set -uo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT" "${2:-product}" >"$OUT/stdout.log" 2>&1
code=$?
tail -5 "$OUT/stdout.log"
echo "check exit $code" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
exit $code
