#!/usr/bin/env bash
# EDGE-008: one full run on a fresh live cluster (4 Docker machines, 3 controllers) plus a second cluster for the foreign tokens.
#
#   bash run.sh product ~/nca123/rel/nca-2d68f36e      the product
#   bash run.sh control ~/nca123/rel/mut-EDGE-008      the build whose limit=0 means the default page (see limit-zero-is-default.patch)
#
# Run from the clone, exports LIVE_PREFIX / LIVE_SUBNET_PREFIX / LIVE_CLONE first. Output: evidence/assets/EDGE-008/<mode>/.
# The cluster is removed at the end (live clean, second.sh down); nothing is left with the prefix.
set -uo pipefail
MODE=${1:?product|control}
export NCA_BIN=${2:?binary}
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge008} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
export NCA_BIN_NAME=$(basename "$NCA_BIN")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/../../evidence/assets/EDGE-008/$MODE
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
cd "$HERE/../../../../.."
{
    date -u
    uptime
    echo "commit $(git rev-parse HEAD)"
    echo "binary $NCA_BIN_NAME sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    python3 --version
    docker --version
    echo "free on C: $(df -h /mnt/c | tail -1 | awk '{print $4}')"
} >"$OUT/uptime.txt" 2>&1
~/nca123/bin/live clean >/dev/null 2>&1
bash "$HERE/second.sh" down >/dev/null 2>&1
~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 2; }
bash "$HERE/second.sh" up >"$OUT/second.log" 2>&1 || { tail -5 "$OUT/second.log"; exit 2; }
echo "clusters up $(date -u +%T), load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUT/uptime.txt"
python3 "$HERE/fill.py" a --out "$OUT" >"$OUT/fill.log" 2>&1 || { tail -5 "$OUT/fill.log"; exit 2; }
python3 "$HERE/fill.py" b --out "$OUT" >>"$OUT/fill.log" 2>&1 || { tail -5 "$OUT/fill.log"; exit 2; }
echo "filled $(date -u +%T), load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT" >"$OUT/check.log" 2>&1
CODE=$?
echo "check exit $CODE, finished $(date -u +%T)" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
tail -30 "$OUT/check.log"
bash "$HERE/second.sh" down >/dev/null 2>&1
~/nca123/bin/live clean >"$OUT/clean.log" 2>&1
rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/uptime.txt"
exit $CODE
