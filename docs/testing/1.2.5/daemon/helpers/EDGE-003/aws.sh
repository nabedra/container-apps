#!/usr/bin/env bash
# EDGE-003 on a test machine (scripts/aws/check): the product, then the control, which must fail.
# minutes: 60
# build: control docs/testing/1.2.5/daemon/helpers/EDGE-003/final/control.patch
set -euo pipefail
run=$(dirname "$0")/run.sh
bash "$run" "$NCA_BIN" "$RECORD_OUT/product"
if bash "$run" "$NCA_BIN_control" "$RECORD_OUT/control" 2>&1 | tee "$RECORD_OUT/control.log"; then
    echo "the control passed"
    exit 1
fi
grep -q '^failed: p4 m5 cluster id unchanged' "$RECORD_OUT/control.log" ||
    { echo "the control failed for another reason than a new cluster on an enrolled machine"; exit 1; }
echo "the product passed and the control started another cluster, as it must"
