#!/usr/bin/env bash
# COR-206. Usage: run.sh live|control|sim OUT_DIR [sim: SEEDS DEPLOYS, for a shake-out]
#   live     sentences (1) to (4)                                       (live_check.py)
#   control  setup and sentence (1) against a daemon that prunes; NCA_BIN must name it; exits non-zero when the check fails
#   sim      sentence (5), seeds 1 to 50 with 20 deploys each           (sim.py)
# Each builds its own cluster of 3 machines (cluster.sh) and removes it. Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor206} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?mode}
OUT=$(realpath -m "${2:?out dir}")
mkdir -p "$OUT"
export PYTHONDONTWRITEBYTECODE=1

{ date -u; uptime; python3 --version; nproc; free -m | head -2; uname -r; docker version --format 'docker {{.Server.Version}}'; } >"$OUT/host.txt" 2>&1
bash "$HERE/cluster.sh" up "$OUT/cluster.log" || { echo "cluster exit 2" >"$OUT/result.txt"; bash "$HERE/cluster.sh" down >/dev/null 2>&1; exit 2; }
status=2
case $MODE in
live) python3 "$HERE/live_check.py" "$OUT" 2>&1 | tee "$OUT/run.log"; status=${PIPESTATUS[0]} ;;
control) python3 "$HERE/live_check.py" "$OUT" --until P1 2>&1 | tee "$OUT/run.log"; status=${PIPESTATUS[0]} ;;
sim) python3 "$HERE/sim.py" "$OUT" ${3:+"$3"} ${4:+"$4"} 2>&1 | tee "$OUT/run.log"; status=${PIPESTATUS[0]} ;;
*) echo "unknown mode $MODE" ;;
esac
for m in m1 m2 m3; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o cat 2>/dev/null |
        grep -E ' (ERROR|WARN) |panic' | grep -vE 'nca_v1\.' | tail -n 100 >"$OUT/daemon-warnings-$m.log"
done
uptime >>"$OUT/host.txt"
echo "$MODE exit $status" >"$OUT/result.txt"
bash "$HERE/cluster.sh" down >"$OUT/down.log" 2>&1
echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "^$LIVE_PREFIX-") networks $(docker network ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX-") volumes $(docker volume ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX-")" | tee -a "$OUT/host.txt"
exit "$status"
