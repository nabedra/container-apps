#!/usr/bin/env bash
# SEC-002 run. Usage: run.sh OUT_DIR      (KEEP=1 leaves the fleet up, REUSE=1 uses the fleet that is up)
# A fleet of four idle machines, the check (20 seeds of part S, then part L: the real `nca join` on the fourth machine), then
# everything of this prefix is removed unless KEEP=1. Exit 0 when every check holds.
#   product:  NCA_BIN=~/nca123/rel/nca-2d68f36e bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-SEC-002 bash run.sh OUT/control
#             (mutant built with ~/nca123/bin/mutant helpers/SEC-002/accept-dead-tokens.patch ~/nca123/rel/mut-SEC-002 2d68f36e)
# CHECK_ARGS="--seeds 3-3 --no-live" runs part of it.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec002} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t13}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2d68f36e} FLEET_SIZE=4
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
