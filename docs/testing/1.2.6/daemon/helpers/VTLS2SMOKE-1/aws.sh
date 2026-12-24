#!/usr/bin/env bash
# The cluster harness of VTLS-002 once on the release before the product of 1.2.6: bring-up, the two
# fixtures, the tap, deploy, the adapter's steps, collecting. No sentence of the record is judged.
# minutes: 40
# judged: no
VTLS002_SMOKE=1 bash "$(dirname "$0")/../VTLS-002/run.sh" "$NCA_BIN" "$RECORD_OUT/smoke" 2>&1 | tee "$RECORD_OUT/smoke.log"
exit 0
