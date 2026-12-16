#!/usr/bin/env bash
# EDGE-031 live run. Usage: run.sh OUT_DIR      (KEEP=1 leaves the fleet up, SKIP_RECOMPUTED=1 leaves out the recomputed-trailer section)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). A fleet of four idle machines, the check, then everything of
# this prefix is removed (machines, registry, client, network, volumes, $LIVE_WORK with the backup, the restore authority and the keys)
# unless KEEP=1. Exit 0 when every assertion holds.
#   product:  NCA_BIN=~/nca123/rel/nca-99c364ed bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-EDGE-031 SKIP_RECOMPUTED=1 bash run.sh OUT/control   (build: skip-checksum.patch on 99c364ed)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge031} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t3}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed} FLEET_SIZE=4
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
bash "$FLEET" clean >/dev/null 2>&1
bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; uptime; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m4" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m4" nca --version; docker exec "$LIVE_PREFIX-m4" sha256sum /usr/local/bin/nca; uname -r; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" ${SKIP_RECOMPUTED:+--skip-recomputed} >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
{ uptime; cut -d' ' -f1-3 /proc/loadavg; } >>"$OUT/env.txt"
grep -E "^(FAIL)|assertions hold|Traceback|EXCEPTION|exit " "$OUT/stdout.log" | cut -c1-300 | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
fi
exit "$rc"
