#!/usr/bin/env bash
# RES-015 live run. Usage: run.sh LABEL APP STOP_AT_MIB
#   needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and a running cluster (live prepare && live enroll), the image from image.sh
#   and, for the real check, machines whose Docker has no default log limit (dockerdefault.sh nolimit).
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/out
mkdir -p "$OUT"
df -h /mnt/c | tail -1 >"$OUT/$1-df.txt"
uptime >"$OUT/$1-uptime.txt"
python3 "$HERE/check.py" "$OUT" "$LIVE_SUBNET_PREFIX.29:5000/live/res015:1" "$2" "$1" "$3" 2>&1 | cut -c1-400
echo "exit ${PIPESTATUS[0]}" >>"$OUT/$1-uptime.txt"
uptime >>"$OUT/$1-uptime.txt"
