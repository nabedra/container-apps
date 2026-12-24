#!/usr/bin/env bash
# COR-034: a cluster of three machines. Usage: setup.sh OUT_DIR
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN in the environment.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export FLEET_SIZE=3
uptime >"$OUT/uptime-setup.txt"
bash "$HERE/../shared/fleet.sh" up "$OUT/fleet-up.log" || { tail -5 "$OUT/fleet-up.log"; exit 2; }
python3 "$HERE/setup_cluster.py" 2>&1 | tee "$OUT/setup.log"
rc=${PIPESTATUS[0]}
uptime >>"$OUT/uptime-setup.txt"
exit "$rc"
