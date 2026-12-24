#!/usr/bin/env bash
# COR-034 run. Usage: run.sh OUT_DIR [--smoke] [--part A|B|AB]   (cluster up: setup.sh)
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE. The SDK is the clone's own.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
uptime >>"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/${LIVE_CLONE:?}/sdk/python/src
python3 "$HERE/check.py" "$OUT" "$@" 2>&1 | tee -a "$OUT/check-stdout.log"
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
