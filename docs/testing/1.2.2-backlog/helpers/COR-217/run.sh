#!/usr/bin/env bash
# COR-217 live run. Usage: run.sh OUT_DIR [SEED] [check.py arguments...]   (the cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Writes only below OUT_DIR. Exits non-zero when a required check fails. Prints no key and no secret value.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor217} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
SEED=${2:-217001}
shift 2 2>/dev/null || shift $#
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/check.py" "$OUT" --seed "$SEED" "$@" 2>&1 | tee "$OUT/stdout.log"
rc=${PIPESTATUS[0]}
echo "check exit $rc" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
exit "$rc"
