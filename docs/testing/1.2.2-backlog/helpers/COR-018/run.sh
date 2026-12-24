#!/usr/bin/env bash
# COR-018 live run. Usage: run.sh OUT_DIR product|control [SEEDS] [FINAL]
#   product: NCA_BIN=~/nca123/rel/nca-f9505e7c, SEEDS default 1-50, FINAL=1 runs the final stage (m5 joins, a fifth join is tried)
#   control: NCA_BIN=~/nca123/rel/mut-COR-018, built with
#            ~/nca123/bin/mutant helpers/COR-018/leave-never-removes.patch ~/nca123/rel/mut-COR-018 f9505e7c ; use SEEDS=1
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE in the environment. Sets the fleet up unless SKIP_SETUP=1 (up.sh: five machine
# containers, m1 init with a pod CIDR of 4 blocks, m2 and m3 joined as controllers), then runs run.py. A run that stops at a
# harness fault is resumed with SKIP_SETUP=1 and the remaining seeds (see the note); run.py itself keeps no state between
# runs but the cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor018} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t11}
MODE=${2:-product}
if [ "$MODE" = control ]; then export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-COR-018}; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-f9505e7c}; fi
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
export SEEDS=${3:-1-50} FINAL=${4:-1}
if [ "${SKIP_SETUP:-0}" != 1 ]; then
  bash "$HERE/../shared/fleet.sh" clean >/dev/null 2>&1 || true
  sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
  uptime >"$OUT/uptime-start.txt"
  nice -n 19 bash "$HERE/up.sh" "$OUT/up.log" || { echo "setup failed"; exit 2; }
fi
python3 "$HERE/run.py" "$OUT" "$MODE" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/stdout.log"
uptime >>"$OUT/uptime-start.txt"
tail -n 5 "$OUT/stdout.log"
python3 "$HERE/summarize.py" "$OUT" 2>/dev/null | head -40
[ "${KEEP:-0}" = 1 ] || bash "$HERE/../shared/fleet.sh" clean >/dev/null 2>&1 || true
