#!/usr/bin/env bash
# COR-020 live run. Usage: run.sh OUT_DIR [LABEL]. Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN exported.
# Brings up the 4 machine cluster (controllers m1, m2, m4), runs check.py, leaves the cluster up (live clean is the caller's).
set -uo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}" "${NCA_BIN:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime > "$OUT/uptime.txt"
sha256sum "$NCA_BIN" | cut -d' ' -f1 > "$OUT/binary.sha256"
~/nca123/bin/live prepare > "$OUT/up.log" 2>&1 && ~/nca123/bin/live enroll >> "$OUT/up.log" 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
python3 "$HERE/check.py" "$OUT" "${2:-product}" > "$OUT/stdout.log" 2>&1
code=$?
echo "check exit $code" >> "$OUT/uptime.txt"; uptime >> "$OUT/uptime.txt"
exit $code
