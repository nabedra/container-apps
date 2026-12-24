#!/usr/bin/env bash
# COR-095 live run. Usage: run.sh OUT_DIR [check.py arguments]   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Without arguments: seeds 1..20. The fifth machine m5 (8 CPUs) is created here and joins during the check; it is removed
# at the end (`live clean` does not know it). GATE=1 waits for a 1-minute load average below 8 before the check
# (wait-load.sh, up to 30 minutes). For the control: live clean, then the same with NCA_BIN=~/nca123/rel/mut-COR-095.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor095} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
{ uptime; sha256sum "$NCA_BIN"; } >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src PYTHONDONTWRITEBYTECODE=1
if ! docker inspect "$LIVE_PREFIX-m5" >/dev/null 2>&1; then
    bash "$HERE/addmachine.sh" create >"$OUT/m5-create.log" 2>&1
    echo "m5 create exit $?" >>"$OUT/uptime.txt"
fi
if [ "${GATE:-0}" = 1 ]; then
    bash "$HERE/wait-load.sh" >"$OUT/gate.log" 2>&1
    echo "gate exit $?" >>"$OUT/uptime.txt"
fi
uptime >>"$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT" "$@" 2>&1 | tee "$OUT/check.log" | cut -c1-2500
echo "check exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
bash "$HERE/addmachine.sh" remove >>"$OUT/m5-create.log" 2>&1
uptime >>"$OUT/uptime.txt"
