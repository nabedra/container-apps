#!/usr/bin/env bash
# IDM-203 on a live cluster of 4 Docker machines (3 controllers). The real run uses the release binary; CONTROL=1 uses the
# mutant built from ignore-key.patch (`~/nca123/bin/mutant ignore-key.patch ~/nca123/rel/mut-IDM-203 2d68f36e`).
# Usage: bash run.sh            about 10 minutes with the cluster; leaves nothing behind (`live clean` at the end)
#        CONTROL=1 bash run.sh  the same check against the mutant, assets in assets/IDM-203/control
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm203} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/../../evidence/assets/IDM-203
if [ "${CONTROL:-0}" = 1 ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-IDM-203
    OUT=$OUT/control
else
    export NCA_BIN=$HOME/nca123/rel/nca-2d68f36e
fi
mkdir -p "$OUT"
{ date -u; uptime; python3 --version; sha256sum "$NCA_BIN" | cut -c1-16; df -h /mnt/c | tail -1; } >"$OUT/uptime.txt" 2>&1
# SKIP_UP=1: the cluster of this prefix is already up. KEEP=1: leave it up afterwards.
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
    ~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; ~/nca123/bin/live clean >/dev/null 2>&1; exit 2; }
fi
NCA_FULL=1 python3 "$HERE/check.py" --seeds 20 --out "$OUT" >"$OUT/run.log" 2>&1
echo "check exit $?" | tee -a "$OUT/uptime.txt"
tail -1 "$OUT/run.log"
uptime >>"$OUT/uptime.txt"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >"$OUT/clean.log" 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/uptime.txt"
fi
