#!/usr/bin/env bash
# EDGE-004 run. Usage: run.sh OUT_DIR      (KEEP=1 leaves the fleet up, REUSE=1 uses the fleet that is up)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). A fleet of five idle machines, the check
# (20 seeds, then the live part at /28), then everything of this prefix is removed unless KEEP=1. Exit 0 when every check holds.
#   product:  NCA_BIN=~/nca123/rel/nca-2b0f1eaa bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-EDGE-004 bash run.sh OUT/control   (mutant built from charge-survives-refusal.patch on 2b0f1eaa)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t11}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2b0f1eaa} FLEET_SIZE=5
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${REUSE:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    nice -n 10 bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; uptime; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m4" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m4" nca --version; docker exec "$LIVE_PREFIX-m4" sha256sum /usr/local/bin/nca; uname -r; } >"$OUT/env.txt" 2>&1
nice -n 10 python3 "$SELF/check.py" "$OUT" ${CHECK_ARGS:-} >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
tail -3 "$OUT/stdout.log"
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
fi
exit "$rc"
