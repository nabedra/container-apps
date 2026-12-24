#!/usr/bin/env bash
# COR-124 run. Usage: run.sh OUT_DIR [--seeds 1,2,...]
#   fleet:    LIVE_PREFIX=nca-bl-cor124 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t5 NCA_BIN=$HOME/nca123/rel/nca-f9505e7c \
#             FLEET_SIZE=5 bash helpers/shared/fleet.sh up LOG ; python3 helpers/COR-124/enroll.py
#   product:  bash run.sh OUT/product
#   control:  same fleet built with NCA_BIN=$HOME/nca123/rel/mut-COR-124 (mutant of backup-not-one-index.patch), then bash run.sh OUT/control
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor124} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t5}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX} PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
git -C "$HERE" rev-parse HEAD >"$OUT/commit.txt"
nice -n 5 python3 "$HERE/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
echo "check exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
tail -n 12 "$OUT/stdout.log" | cut -c1-300
