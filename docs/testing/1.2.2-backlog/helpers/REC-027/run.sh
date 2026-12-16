#!/usr/bin/env bash
# REC-027 live run. Usage: run.sh OUT_DIR      (KEEP=1 leaves the fleet up)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). One full run: a fleet of five idle machines,
# the check, then everything of this prefix is removed (machines, registry, client, network, volumes, $LIVE_WORK with the
# backup, the restore authority and the keys) unless KEEP=1. Exit 0 when every assertion holds.
#   product:  NCA_BIN=~/nca123/rel/nca-62699a1a bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-REC-027  bash run.sh OUT/control    (mutant built from keep-old-machines.patch)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec027} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-62699a1a} FLEET_SIZE=5
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
bash "$FLEET" clean >/dev/null 2>&1
bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
bash "$FLEET" push-image rec027:1 >>"$OUT/up.log" 2>&1 || { echo "push-image failed"; exit 2; }
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m4" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m4" nca --version; uname -r; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^(PASS|FAIL|EXCEPTION)|assertions hold|Traceback|exit " "$OUT/stdout.log" | cut -c1-260 | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
fi
exit "$rc"
