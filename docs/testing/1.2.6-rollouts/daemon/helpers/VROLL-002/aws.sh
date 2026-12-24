#!/usr/bin/env bash
# VROLL-002: a version that breaks on real requests never takes over. EXPECTED.md says what counts.
# minutes: 100
# timed: yes
#
# TO FILL IN once origin/rollouts/trial exists: the control, the product with a trial that never fails.
# Write control.patch beside this file and add, among the lines above, one that reads (after the "#"):
#     build: control docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/control.patch
set -euo pipefail
here=$(dirname "$0")
export PATH=$PATH:/usr/sbin
mkdir -p "$RECORD_OUT"

product=0 control=0
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" product || product=$?
if [ -n "${NCA_BIN_control:-}" ]; then
    bash "$here/run.sh" "$NCA_BIN_control" "$RECORD_OUT/control" control || control=$?
else
    echo "NOT OBSERVED control: no control build"
    control=1
fi
echo "product: exit $product, control: exit $control"
[ "$product" = 0 ] && [ "$control" = 0 ]
