#!/usr/bin/env bash
# COR-106 run. Usage: run.sh OUT_DIR      (KEEP=1 leaves the fleet up, REUSE=1 uses the fleet that is up)
# A fleet of five idle machines (FLEET_SIZE=5), the check, then everything of this prefix is removed unless KEEP=1.
#   rehearsal (harness only, not counted):  KEEP=1 CHECK_ARGS="--seeds 1-0" bash run.sh OUT/rehearsal
#   product (20 seeds):                     REUSE=1 CHECK_ARGS="--no-rehearsal --no-cluster" bash run.sh OUT/product
#   control (mutant daemon, 3 seeds):       NCA_BIN=~/nca123/rel/mut-COR-106 CHECK_ARGS="--seeds 1-3 --no-rehearsal" bash run.sh OUT/control
#       (mutant: ~/nca123/bin/mutant helpers/COR-106/inclusive-cursor.patch ~/nca123/rel/mut-COR-106 dc345086)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor106} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t13}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-dc345086} FLEET_SIZE=5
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
