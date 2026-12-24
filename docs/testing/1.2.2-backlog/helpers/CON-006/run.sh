#!/usr/bin/env bash
# CON-006: the check on the running live cluster. Writes only below OUT_DIR (and its key-holding work files below the live
# work directory, removed at the end). Counts can be lowered for a shake-out or the control with CHECK_ARGS.
#   export LIVE_PREFIX=nca-bl-con006 LIVE_SUBNET_PREFIX=172.31.233 LIVE_CLONE=t2
#   ~/nca123/bin/live prepare && ~/nca123/bin/live enroll && bash run.sh OUT_DIR
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
mkdir -p "${1:?usage: run.sh OUT_DIR}"
OUT="$(cd "$1" && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-con006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
BIN=$HOME/nca123/live-$LIVE_PREFIX/nca
{
    echo "commit $(git -C "$REPO" rev-parse HEAD)"
    echo "binary $($BIN --version) sha256 $(sha256sum "$BIN" | cut -d' ' -f1)"
    echo "host $(nproc) CPUs, $(free -g | awk '/^Mem/ {print $2}') GiB, kernel $(uname -r), Docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "uptime $(uptime)"
} | tee "$OUT/run.log"
# The record's cluster has 3 machines: the fixture's worker leaves, the 3 controllers stay.
~/nca123/bin/live cli m3 machine leave >>"$OUT/run.log" 2>&1
for _ in $(seq 60); do
    ~/nca123/bin/live cli m1 cluster status 2>/dev/null | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["machine_count"] != 3)' && break
    sleep 2
done
# shellcheck disable=SC2086
python3 "$HERE/check.py" --out "$OUT" ${CHECK_ARGS:-} 2>&1 | tee -a "$OUT/run.log"
code=${PIPESTATUS[0]}
echo "uptime $(uptime)" | tee -a "$OUT/run.log"
echo "check exit $code" | tee "$OUT/exit.txt"
exit "$code"
