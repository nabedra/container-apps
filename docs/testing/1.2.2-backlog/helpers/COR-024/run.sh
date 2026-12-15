#!/usr/bin/env bash
# COR-024 live run. Usage: run.sh OUT_DIR
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN exported. Brings up the 4 machine cluster, fills it,
# then compares the socket and TLS 7400 of machine 2. Exit 1 when a required check fails. `live clean` afterwards.
set -uo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}" "${NCA_BIN:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime > "$OUT/uptime.txt"
sha256sum "$NCA_BIN" > "$OUT/binary.sha256"
~/nca123/bin/live prepare > "$OUT/up.log" 2>&1 && ~/nca123/bin/live enroll >> "$OUT/up.log" 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
python3 "$HERE/fill.py" "$OUT" > "$OUT/fill.log" 2>&1 || { echo "fill failed" >&2; tail -5 "$OUT/fill.log" >&2; exit 2; }
python3 "$HERE/check.py" "$OUT" > "$OUT/check.log" 2>&1
code=$?
echo "check exit $code" >> "$OUT/uptime.txt"; uptime >> "$OUT/uptime.txt"
exit $code
