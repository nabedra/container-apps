#!/usr/bin/env bash
# COR-210 check. Usage: run.sh OUT_DIR [product|control-overlap|control-burst]
# The cluster must be up (live prepare && live enroll) with the build under test as NCA_BIN.
# Writes only below OUT_DIR; exits non-zero when a judged line fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor210} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
case $MODE in
product) PARTS="p1 p2 p3 p4 p5live p5seeds p6live p6seeds" ;;
control-overlap) PARTS="p3" ;;
control-burst) PARTS="p5live" ;;
*) echo "unknown mode $MODE" >&2; exit 2 ;;
esac
mkdir -p "$OUT"
for m in m1 m2 m4; do
  printf '%s ' "$m"
  docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca
done | tee "$OUT/binary.sha256"
uptime | tee "$OUT/uptime.txt"
bash "$HERE/up.sh" 2>&1 | tee "$OUT/up.log"
[ "${PIPESTATUS[0]}" = 0 ] || { echo "up exit 1" >>"$OUT/uptime.txt"; exit 1; }
python3 -u "$HERE/collect.py" "$OUT" $PARTS 2>&1 | tee "$OUT/collect.log"
collect=${PIPESTATUS[0]}
echo "collect exit $collect" >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" $PARTS 2>&1 | tee "$OUT/check.log"
analyze=${PIPESTATUS[0]}
echo "analyze exit $analyze" >>"$OUT/uptime.txt"
uptime | tee -a "$OUT/uptime.txt"
[ "$collect" = 0 ] && [ "$analyze" = 0 ]
