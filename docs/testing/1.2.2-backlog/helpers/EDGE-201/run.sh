#!/usr/bin/env bash
# EDGE-201 run. Usage: run.sh OUT_DIR       (KEEP=1 leaves the fleet up, REUSE=1 uses the fleet that is up)
# A fleet of idle machines (6 for the product, 3 for the control), the check, then everything of this prefix is removed unless KEEP=1.
#   product:  bash run.sh OUT/product                 about 25 minutes (the live part waits 15 minutes of real clock)
#   matrix:   MATRIX_ONLY=1 bash run.sh OUT/matrix    about 8 minutes: M, M+, L, S on 3 controllers alone (the rerun of the matrix, see the note)
#   control:  CONTROL=1 bash run.sh OUT/control       about 15 minutes; needs the mutant, built with
#             ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-201/omitted-max-uses-is-unlimited.patch ~/nca123/rel/mut-EDGE-201 acee3f27
# CHECK_ARGS="--phases D,T" runs part of it. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge201} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX} PYTHONDONTWRITEBYTECODE=1
if [ "${CONTROL:-0}" = 1 ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-EDGE-201 FLEET_SIZE=3
    EXTRA=--control
elif [ "${IDLE_ONLY:-0}" = 1 ]; then
    export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-acee3f27} FLEET_SIZE=3
    EXTRA=--idle-only
elif [ "${MATRIX_ONLY:-0}" = 1 ]; then
    export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-acee3f27} FLEET_SIZE=3
    EXTRA=--matrix-only
else
    export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-acee3f27} FLEET_SIZE=6
    EXTRA=
fi
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${REUSE:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    nice -n 10 bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; uptime; date -u; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version; docker exec "$LIVE_PREFIX-m1" sha256sum /usr/local/bin/nca; uname -r; tcpdump --version 2>&1 | head -1
  df -h /mnt/c | tail -1; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" $EXTRA ${CHECK_ARGS:-} >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
{ date -u; uptime; } >>"$OUT/env.txt"
python3 "$SELF/summarize.py" "$OUT" >"$OUT/summary.txt" 2>&1
tail -3 "$OUT/stdout.log"
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/env.txt"
fi
exit "$rc"
