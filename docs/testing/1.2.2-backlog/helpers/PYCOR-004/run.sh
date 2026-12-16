#!/usr/bin/env bash
# PYCOR-004: one Cluster shared by 16 threads. `product`: the check on the SDK of this clone (scripted part, then the live part on a
# cluster of 3 controllers and a worker behind a resetting TCP relay). `control`: the scripted part on a copy of the SDK in which every
# thread uses one shared connection. `all` (default): both, in this order.
# Usage: bash run.sh [product|control|all]   (python3 = 3.14; about 10 minutes for the product, about 20 minutes at most for the control)
#   SKIP_UP=1 reuses a running cluster of the prefix.
#   PART=scripted|live|both and RUN_DIR=<subfolder of the assets> choose what `product` runs and where it writes
#   (the second run of the live part: PART=live RUN_DIR=run-2; the first run, both parts, is in run-1).
#   LIVE_PREFIX=nca-bl-pycor004 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t2 NCA_BIN=~/nca123/rel/nca-99c364ed
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-004"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
STEP=${1:-all}
PART=${PART:-both}
PDIR="$OUT/${RUN_DIR:-.}"
mkdir -p "$OUT/control" "$PDIR"
cd "$REPO"

if [ "$STEP" = product ] || [ "$STEP" = all ]; then
    if [ "${SKIP_UP:-0}" != 1 ] && [ "$PART" != scripted ]; then
        ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
    fi
    {
        echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
        echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "uptime $(uptime)"
        echo "== check on the SDK of this clone, part $PART =="
    } | tee "$PDIR/run.log"
    python3 "$HERE/check.py" --part "$PART" --out "$PDIR" 2>&1 | tee -a "$PDIR/run.log"
    echo "exit code ${PIPESTATUS[0]}" | tee -a "$PDIR/run.log"
    echo "uptime $(uptime)" | tee -a "$PDIR/run.log"
fi

if [ "$STEP" = control ] || [ "$STEP" = all ]; then
    MUT="$HOME/nca123/rel/mut-PYCOR-004"
    mkdir -p "$MUT"
    python3 "$HERE/mutate.py" sdk/python/src "$MUT" >/dev/null || exit 2
    cp "$MUT/mutation.diff" "$OUT/control/mutation.diff"
    {
        echo "== negative control: a copy of the SDK in which all threads share one connection =="
        cat "$OUT/control/mutation.diff"
        echo "uptime $(uptime)"
    } | tee "$OUT/control/run.log"
    NCA_SDK_SRC="$MUT/src" python3 "$HERE/check.py" --part scripted --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
    echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
    rm -rf "$MUT"
    git status --short sdk daemon | tee -a "$OUT/control/run.log"
    echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
fi
