#!/usr/bin/env bash
# COR-047, one part in one call: cluster and check. Usage: runner.sh live|slow|core|shake OUT_DIR
# live   fresh cluster of four machines, run.sh (the record's live part), summarize.py
# slow   fresh cluster, slow.py (for the note: a registry that does not answer the platform lookup)
# core   run_core.sh product and mutant (no cluster)
# shake  uncounted: every step once, with short holds and 30 seeds
# The cluster is removed only by "shake" (between its parts); the caller runs `live clean` otherwise.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t13} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.119} LIVE_CLONE=${LIVE_CLONE:-t13}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PART=${1:?part}
OUT=$(realpath -m "${2:?out dir}")
mkdir -p "$OUT"

cluster() {
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll || { echo "cluster exit 2" >>"$OUT/cluster.txt"; exit 2; }
    if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q "wg could not configure"; then
        echo "runner without WireGuard" >"$OUT/wireguard.txt"
        exit 97
    fi
}
live_part() {
    cluster
    bash "$HERE/run.sh" "$OUT/live"
    python3 "$HERE/summarize.py" "$OUT/live" >"$OUT/live/summary.log" 2>&1
    grep -E '^(PASS|FAIL|info-false|summary)' "$OUT/live/summary.log"
}
slow_part() {
    cluster
    mkdir -p "$OUT/slow"
    PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src python3 "$HERE/slow.py" "$OUT/slow" 2>&1 | tee "$OUT/slow/slow.log"
    echo "slow exit ${PIPESTATUS[0]}" >>"$OUT/slow/status.txt"
}
core_part() {
    bash "$HERE/run_core.sh" product "$OUT/core-product.log"
    echo "core-product exit $?" >>"$OUT/core-status.txt"
    bash "$HERE/run_core.sh" mutant "$OUT/core-mutant.log"
    echo "mutant run of the core ended with status $?" >>"$OUT/core-status.txt"
    cat "$OUT/core-status.txt"
}
case $PART in
live) live_part ;;
slow) slow_part ;;
core) core_part ;;
shake)
    export COR047_OBSERVE=12 COR047_SEEDS=30
    live_part
    ~/nca123/bin/live clean
    slow_part
    core_part
    ;;
*) echo "unknown part $PART" >&2; exit 2 ;;
esac
