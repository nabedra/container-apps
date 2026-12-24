#!/usr/bin/env bash
# VING-002: nothing a cluster does to itself loses a request. EXPECTED.md says what counts.
# `old` is the release build of 1.2.5, the negative control. `next` is the product calling itself 1.2.7, for (5).
# minutes: 60
# timed: yes
# build: old 5deee38c
# build: next docs/testing/1.2.6/daemon/helpers/VING-002/next-version.patch
set -euo pipefail
here=$(dirname "$0")
mkdir -p "$RECORD_OUT"
export PATH=$PATH:/usr/sbin

product=0 control=0
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" product "$NCA_BIN_next" || product=$?
PHASES="${CONTROL_PHASES:-1 3 5}" bash "$here/run.sh" "$NCA_BIN_old" "$RECORD_OUT/control" control || control=$?
echo "product: exit $product, control: exit $control"
[ "$product" = 0 ] && [ "$control" = 0 ]
