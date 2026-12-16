#!/usr/bin/env bash
# REC-028 live run. Usage: run.sh OUT_DIR      (KEEP=1 leaves the fleet up, REUSE=1 uses the fleet that is up, SMOKE=1 only tests the tools)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). A fleet of five idle machines, the check, then everything of
# this prefix is removed (machines, registry, client, network, volumes, $LIVE_WORK with the backup, the restore authority and the keys)
# unless KEEP=1. Exit 0 when every assertion holds.
#   product:  NCA_BIN=~/nca123/rel/nca-b1112ce3 bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-REC-028  bash run.sh OUT/control    (mutant built from forget-volume-pin.patch)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec028} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t3}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-b1112ce3} FLEET_SIZE=5
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${REUSE:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
    bash "$FLEET" push-image rec028:1 >>"$OUT/up.log" 2>&1 || { echo "push-image failed"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; uptime; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m4" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m4" nca --version; docker exec "$LIVE_PREFIX-m4" sha256sum /usr/local/bin/nca; uname -r; } >"$OUT/env.txt" 2>&1
if [ -n "${SMOKE:-}" ]; then
    python3 "$SELF/check.py" "$OUT" --smoke >"$OUT/stdout.log" 2>&1
else
    python3 "$SELF/check.py" "$OUT" >"$OUT/stdout.log" 2>&1
fi
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^\[.*\] (PASS|FAIL|EXCEPTION|SUMMARY|SMOKE)|assertions hold|Traceback|exit |Error" "$OUT/stdout.log" | cut -c1-300 | tail -150
if [ -z "${KEEP:-}" ] && [ -z "${SMOKE:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
fi
exit "$rc"
