#!/usr/bin/env bash
# VTLS-002 on a test machine (scripts/aws/check): the product, then the build that never renews.
# Exit 0 only if all six sentences held on the product and sentence (1) failed on the control.
# minutes: 100
# timed: yes
#
# TO FILL IN once 1.2.6 exists: control.patch beside this file (the product with renewals switched off),
# and then this line, without the second "#":
# # build: control docs/testing/1.2.6/daemon/helpers/VTLS-002/control.patch
set -euo pipefail
here=$(dirname "$0")

rc=0
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" || rc=1

if [ -z "${NCA_BIN_control:-}" ]; then
    echo "NOT OBSERVED negative control: no build that never renews"
    exit 1
fi
# The control only has to show (1): certificates of 2 minutes make its run short.
ACME_LIFETIME=120 bash "$here/run.sh" "$NCA_BIN_control" "$RECORD_OUT/control" || true
if grep -q '^(1) FAIL' "$RECORD_OUT/control/judged.txt"; then
    echo "PASS negative control: the build that never renews fails (1): $(grep '^(1)' "$RECORD_OUT/control/judged.txt")"
else
    echo "FAIL negative control: $(grep '^(1)' "$RECORD_OUT/control/judged.txt" || echo 'it was not judged')"
    rc=1
fi
exit "$rc"
