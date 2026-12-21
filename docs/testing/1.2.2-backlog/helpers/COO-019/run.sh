#!/usr/bin/env bash
# COO-019. Usage (from the clone root, with a fleet of five idle machines made by helpers/shared/fleet.sh up):
#   export LIVE_PREFIX=nca-bl-coo019 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t9 FLEET_SIZE=5
#   NCA_BIN=~/nca123/rel/nca-dc345086 bash docs/testing/1.2.2-backlog/helpers/shared/fleet.sh up OUT/fleet-up.log
#   bash docs/testing/1.2.2-backlog/helpers/COO-019/run.sh product OUT    seeds 1..50, then the live run
#   bash docs/testing/1.2.2-backlog/helpers/COO-019/run.sh control OUT    seeds 5 7 8 24, then the live run (fleet made with the mutant binary)
#   bash docs/testing/1.2.2-backlog/helpers/shared/fleet.sh clean
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX
mode=${1:?product|control}
out=$(realpath -m "${2:?OUT_DIR}")
mkdir -p "$out"
{ echo "start $(date -u +%FT%TZ)"; uptime; } >>"$out/run.meta"
if [ "$mode" = product ]; then seeds=$(seq 1 50); else seeds="5 7 8 24"; fi
python3 -I "$HERE/check.py" seeds "$out" $seeds
python3 -I "$HERE/check.py" live "$out"
{ echo "end $(date -u +%FT%TZ)"; uptime; } >>"$out/run.meta"
