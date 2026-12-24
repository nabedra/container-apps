#!/usr/bin/env bash
# CON-001 on a live cluster of 5 Docker machines (m1..m3 controllers, m4 and m5 the joiners of the live part).
# The real run uses the release binary; CONTROL=1 uses the mutant built from state-machine-skips-uses-check.patch
# (`~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/CON-001/state-machine-skips-uses-check.patch ~/nca123/rel/mut-CON-001 acee3f27`).
# Usage: bash run.sh            about 15 minutes of check after the cluster is up; leaves nothing behind (fleet.sh clean at the end)
#        CONTROL=1 bash run.sh  the same check against the mutant, assets in assets/CON-001/control
# KEEP=1 leaves the cluster up; CHECK_ARGS="--seed-list 7" runs other seeds (a seed's install ids are fixed by the seed: one run
# per cluster, --salt X gives other ones).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-con001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t6}
export FLEET_SIZE=5 PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=${OUT:-$HERE/../../evidence/assets/CON-001}
if [ "${CONTROL:-0}" = 1 ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-CON-001
    OUT=$OUT/control
else
    export NCA_BIN=$HOME/nca123/rel/nca-acee3f27
fi
mkdir -p "$OUT"
{ date -u; uptime; python3 --version; sha256sum "$NCA_BIN" | cut -c1-16; df -h /mnt/c | tail -1; } >"$OUT/uptime.txt" 2>&1
nice -n 19 bash "$HERE/../shared/fleet.sh" up "$OUT/fleet-up.log" || { tail -n 5 "$OUT/fleet-up.log"; bash "$HERE/../shared/fleet.sh" clean >/dev/null 2>&1; exit 2; }
python3 "$HERE/setup_cluster.py" >"$OUT/setup.log" 2>&1 || { tail -n 5 "$OUT/setup.log"; bash "$HERE/../shared/fleet.sh" clean >/dev/null 2>&1; exit 2; }
python3 "$HERE/live_part.py" --out "$OUT" >"$OUT/live.log" 2>&1
echo "live part exit $?" | tee -a "$OUT/uptime.txt"
python3 "$HERE/check.py" --out "$OUT" ${CHECK_ARGS:-} >"$OUT/run.log" 2>&1
echo "check exit $?" | tee -a "$OUT/uptime.txt"
tail -n 2 "$OUT/run.log"
uptime >>"$OUT/uptime.txt"
if [ "${KEEP:-0}" != 1 ]; then
    bash "$HERE/../shared/fleet.sh" clean >"$OUT/clean.log" 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "^$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX")" | tee -a "$OUT/uptime.txt"
fi
