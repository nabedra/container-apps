#!/usr/bin/env bash
# FT-005: the whole check, product and control, one after the other. Usage: run.sh WORK_DIR
# Needs ~/nca123/rel/nca-62699a1a (the product) and a mutant of 62699a1a built from ignore-failed-append.patch:
#   ~/nca123/bin/mutant helpers/FT-005/ignore-failed-append.patch ~/nca123/rel/mut-FT-005 62699a1a
# Each part brings up its own cluster (up.sh), runs run.py, runs analyse.py and removes the cluster, the loop device and its image.
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh WORK_DIR}")
mkdir -p "$OUT"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}

NCA_BIN=${PRODUCT_BIN:-$HOME/nca123/rel/nca-62699a1a} bash "$HERE/up.sh" "$OUT/up-product.log" || exit 2
python3 "$HERE/run.py" "$OUT/product" >"$OUT/product.log" 2>&1
python3 "$HERE/analyse.py" "$OUT/product" >"$OUT/product/analysis.txt"
bash "$HERE/up.sh" "$OUT/up-product.log" clean

NCA_BIN=${MUTANT_BIN:-$HOME/nca123/rel/mut-FT-005} bash "$HERE/up.sh" "$OUT/up-control.log" || exit 2
python3 "$HERE/run.py" "$OUT/control" --control >"$OUT/control.log" 2>&1
python3 "$HERE/analyse.py" "$OUT/control" >"$OUT/control/analysis.txt"
bash "$HERE/up.sh" "$OUT/up-control.log" clean
