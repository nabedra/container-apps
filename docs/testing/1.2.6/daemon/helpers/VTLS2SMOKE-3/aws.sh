#!/usr/bin/env bash
# Trial of VTLS-002 on the final commit: only the smoke's off-and-on part, three times, judging nothing.
# The check itself is not changed: only this test machine's copy of its smoke.sh is replaced.
# minutes: 30
# timed: yes
# judged: no
here=$(dirname "$0")
cp "$here/offon.sh" "$here/../VTLS-002/smoke.sh"
VTLS002_SMOKE=1 ACME_LIFETIME=360 bash "$here/../VTLS-002/run.sh" "$NCA_BIN" "$RECORD_OUT/product" 2>&1 | tee "$RECORD_OUT/product.log"
echo "trial: exit ${PIPESTATUS[0]}"
exit 0
