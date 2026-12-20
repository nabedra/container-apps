#!/usr/bin/env bash
# COR-315 live run. Usage: run.sh product|mutant OUT_DIR
#   product: NCA_BIN defaults to ~/nca123/rel/nca-99c364ed
#   mutant:  ~/nca123/rel/mut-COR-315, built with
#            ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/COR-315/mutant.patch ~/nca123/rel/mut-COR-315 99c364ed
# LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE default to the values of this record. A fresh cluster (the fixture's
# 4 Docker machines) is made unless REUSE=1; e2fsprogs is installed on each machine when it is missing (the machine
# image lacks mkfs.ext4, resize2fs and debugfs). The cluster is removed afterwards unless KEEP=1. Exit 0 when every
# check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor315} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-COR-315; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}; fi
export COR315_LABEL=$MODE
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
if [ -z "${REUSE:-}" ]; then
    "$LIVE" clean >/dev/null 2>&1
    { "$LIVE" prepare && "$LIVE" enroll; } >"$OUT/bringup.log" 2>&1 || { tail -5 "$OUT/bringup.log"; exit 2; }
    for m in m1 m2 m3 m4; do
        docker exec "$LIVE_PREFIX-$m" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null && which mkfs.ext4 resize2fs debugfs' >>"$OUT/bringup.log" 2>&1 &
    done
    wait
fi
REPO=$(cd "$HERE/../../../../.." && pwd)
{
    echo "mode $MODE"; echo "commit $(git -C "$REPO" rev-parse HEAD)"
    echo "binary $NCA_BIN"; sha256sum "$NCA_BIN"
    uptime
    echo "host docker $(docker version --format '{{.Server.Version}}')"; python3 --version
    echo "C: free bytes $(df -B1 --output=avail /mnt/c | tail -1)"
    echo "loop devices before:"; losetup -a
} >"$OUT/env.txt" 2>&1
export PYTHONPATH=$REPO/sdk/python/src
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
{
    echo "check exit $rc"; uptime
    echo "C: free bytes $(df -B1 --output=avail /mnt/c | tail -1)"
    echo "loop devices after:"; losetup -a
} >>"$OUT/env.txt" 2>&1
if [ -z "${KEEP:-}" ]; then "$LIVE" clean >/dev/null 2>&1; fi
exit "$rc"
