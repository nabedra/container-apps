#!/usr/bin/env bash
# IDM-002 on a live cluster of 4 Docker machines (3 controllers). The real run uses the release binary; CONTROL=1 uses the
# mutant built from retry-spends-a-use.patch (`~/nca123/bin/mutant retry-spends-a-use.patch ~/nca123/rel/mut-IDM-002 18e390aa`).
# Usage: bash run.sh            about 20 minutes with the cluster; leaves nothing behind (`live clean` at the end)
#        CONTROL=1 bash run.sh  the same check against the mutant, assets in assets/IDM-002/control
# SKIP_UP=1 reuses a cluster of the prefix, KEEP=1 leaves it up, CHECK_ARGS="--seed-list 99" runs other seeds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm002} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t}
export PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=${OUT:-$HERE/../../evidence/assets/IDM-002}
if [ "${CONTROL:-0}" = 1 ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-IDM-002
    OUT=$OUT/control
else
    export NCA_BIN=$HOME/nca123/rel/nca-18e390aa
fi
mkdir -p "$OUT"
{ date -u; uptime; python3 --version; sha256sum "$NCA_BIN" | cut -c1-16; df -h /mnt/c | tail -1; } >"$OUT/uptime.txt" 2>&1
if [ "${SKIP_UP:-0}" != 1 ]; then
    nice -n 19 ~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -n 5 "$OUT/prepare.log"; exit 2; }
    nice -n 19 ~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -n 5 "$OUT/enroll.log"; ~/nca123/bin/live clean >/dev/null 2>&1; exit 2; }
fi
# shellcheck disable=SC2086
python3 "$HERE/check.py" --out "$OUT" ${CHECK_ARGS:-} >"$OUT/run.log" 2>&1
echo "check exit $?" | tee -a "$OUT/uptime.txt"
tail -n 2 "$OUT/run.log"
uptime >>"$OUT/uptime.txt"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >"$OUT/clean.log" 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
    echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/uptime.txt"
fi
