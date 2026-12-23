#!/usr/bin/env bash
# COR-305 on a test machine (scripts/aws/check): the product, then the control, which must fail on C4.
# minutes: 45
# timed: yes
# build: control docs/testing/1.2.5/daemon/helpers/COR-305/control.patch
set -euo pipefail
here=$(dirname "$0")
results=$HOME/nca127/live-nca-o9
mkdir -p "$RECORD_OUT"
trap 'cp -r "$results"/result-* "$RECORD_OUT/" || true' EXIT
# check.py ends with 0 whatever it saw: its lines say what happened.
bash "$here/run.sh" "$NCA_BIN" product 2>&1 | tee "$RECORD_OUT/product.log"
grep -qE ' [1-9][0-9]* TRUE, 0 FALSE' "$RECORD_OUT/product.log" || { echo "the product failed"; exit 1; }
bash "$here/run.sh" "$NCA_BIN_control" control 2>&1 | tee "$RECORD_OUT/control.log"
grep -q 'CHECK C4 FALSE' "$RECORD_OUT/control.log" || { echo "the control did not fail on C4"; exit 1; }
echo "the product passed and the control failed on C4, as it must"
