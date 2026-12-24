#!/usr/bin/env bash
# The smoke run of VTLS-002 on 1.2.6: every part of the check once on the product, judging nothing, then the
# negative control through its own path (the build that never renews has to fail sentence (1)).
# minutes: 45
# judged: no
# build: control docs/testing/1.2.6/daemon/helpers/VTLS-002/control.patch
here=$(dirname "$0")/../VTLS-002
VTLS002_SMOKE=1 ACME_LIFETIME=180 bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" 2>&1 | tee "$RECORD_OUT/product.log"
echo "smoke of the product: exit ${PIPESTATUS[0]}"
ACME_LIFETIME=120 bash "$here/run.sh" "$NCA_BIN_control" "$RECORD_OUT/control" 2>&1 | tee "$RECORD_OUT/control.log"
echo "run of the control: exit ${PIPESTATUS[0]}"
exit 0
