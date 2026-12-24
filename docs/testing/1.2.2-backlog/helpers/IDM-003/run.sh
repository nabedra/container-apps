#!/usr/bin/env bash
# IDM-003, one job: the seeded part on a fresh cluster of 5 (case order LABEL, LEAVE, DRAIN), and with a fifth argument
# `live3` also the live part on a fresh cluster of 3 afterwards. `control` is the same without aimed repeats (the binary
# in ~/nca123/rel/CURRENT, or NCA_BIN, is then the mutant).
# Usage: LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. bash run.sh OUT_DIR product|control FIRST LAST [live3]
# Writes only below OUT_DIR; keeps `<step> exit <n>` lines in OUT_DIR/exit.txt; removes its clusters.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUT="$(realpath -m "${1:?OUT_DIR}")"
PART=${2:?product|control}
FIRST=${3:?first seed}
LAST=${4:?last seed}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export PYTHONPATH="$REPO/sdk/python/src" PYTHONDONTWRITEBYTECODE=1
export IDM003_LEAVE_FIRST=1
[ "$PART" = product ] && export IDM003_AIM=1
mkdir -p "$OUT/seeds"

overlay_check() { # a runner without WireGuard is a fault of the runner, not of the product
    if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager 2>/dev/null | grep -q "wg could not configure"; then
        echo "runner without WireGuard" >"$OUT/overlay.txt"
        exit 97
    fi
}

N=5 bash "$SELF/up.sh" "$OUT/seeds/up.txt"
rc=$?
echo "up5 exit $rc" >>"$OUT/exit.txt"
cat "$OUT/seeds/up.txt"
if [ $rc -eq 0 ]; then
    overlay_check
    docker exec "$LIVE_PREFIX-m1" sha256sum /usr/local/bin/nca >>"$OUT/seeds/up.txt"
    python3 "$SELF/run.py" "$OUT/seeds" "$PART" "$FIRST" "$LAST"
    echo "seeds exit $?" >>"$OUT/exit.txt"
    python3 "$SELF/summarize.py" "$OUT/seeds/seeds.jsonl" --detail >"$OUT/seeds/summary.txt" 2>&1
    python3 "$SELF/tally.py" "$OUT/seeds/seeds.jsonl" | tee "$OUT/seeds/tally.txt"
    uptime >>"$OUT/seeds/up.txt"
    gzip -9 "$OUT/seeds/seeds.jsonl"
fi
N=5 bash "$SELF/up.sh" "$OUT/seeds/up.txt.clean" clean >/dev/null 2>&1
rm -f "$OUT/seeds/up.txt.clean"

if [ "${5:-}" = live3 ]; then
    mkdir -p "$OUT/live3"
    N=3 bash "$SELF/up.sh" "$OUT/live3/up.txt"
    rc=$?
    echo "up3 exit $rc" >>"$OUT/exit.txt"
    cat "$OUT/live3/up.txt"
    if [ $rc -eq 0 ]; then
        overlay_check
        python3 "$SELF/live3.py" "$OUT/live3"
        echo "live3 exit $?" >>"$OUT/exit.txt"
        uptime >>"$OUT/live3/up.txt"
    fi
    N=3 bash "$SELF/up.sh" "$OUT/live3/up.txt.clean" clean >/dev/null 2>&1
    rm -f "$OUT/live3/up.txt.clean"
fi
cat "$OUT/exit.txt"
