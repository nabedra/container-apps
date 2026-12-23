#!/usr/bin/env bash
# COR-302 live run. Usage: run.sh OUT_DIR [check.py options]   (cluster up: up.sh; same LIVE_PREFIX and LIVE_SUBNET_PREFIX)
# Examples: run.sh out                 the whole check, seeds 1-20
#           run.sh out-control --only a   scenario (a) alone (the negative control runs this against the mutant)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor302} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src PYTHONDONTWRITEBYTECODE=1
uptime >"$OUT/uptime.txt"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" >"$OUT/binary.sha256"
python3 "$HERE/check.py" "$OUT" "$@" >"$OUT/check.log" 2>&1
echo "check exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
