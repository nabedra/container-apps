#!/usr/bin/env bash
# COR-107, on five idle machines: enrols them, then runs the check.
#   LIVE_PREFIX=nca-bl-cor107 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t8 NCA_BIN=binary FLEET_SIZE=5 \
#       bash ../shared/fleet.sh up LOG
#   bash run.sh OUT_DIR                SEEDS="99" for a shake-out; the default is seeds 1 to 20
# The negative control is the same two commands with NCA_BIN=~/nca123/rel/mut-COR-107 at `fleet.sh up`.
# Writes only below OUT_DIR; exits 1 when a required row fails; prints no key.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor107} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX} PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
{ date -u; python3 --version; echo "nproc $(nproc)"; docker --version; uname -r; git -C "$HERE" rev-parse HEAD; df -h /mnt/c | tail -1
  echo "at call: $(uptime)"; } >"$OUT/uptime.txt" 2>&1
python3 "$HERE/enroll.py" >"$OUT/enroll.log" 2>&1
rc=$?
echo "enroll exit $rc" >>"$OUT/uptime.txt"
[ $rc -eq 0 ] || { tail -n 5 "$OUT/enroll.log"; exit $rc; }
# A counted run starts below a 1-minute load of 12; after 30 minutes it starts anyway. A shake-out does not wait.
for _ in $([ -n "${SEEDS:-}" ] || seq 60); do
    awk '{exit !($1 < 12)}' /proc/loadavg && break
    sleep 30
done
echo "check start: $(uptime)" >>"$OUT/uptime.txt"
if [ -n "${SEEDS:-}" ]; then ARGS=(--seed-list "$SEEDS"); else ARGS=(--seeds 20); fi
python3 "$HERE/check.py" "${ARGS[@]}" --out "$OUT" >"$OUT/run.log" 2>&1
rc=$?
{ echo "check exit $rc"; echo "check end: $(uptime)"; } >>"$OUT/uptime.txt"
grep -E ' SUMMARY |^FAILED-ROW|^RESULT|Traceback|Error' "$OUT/run.log" | tail -n 30 | cut -c1-600
exit $rc
