#!/usr/bin/env bash
# minutes: 65
# timed: yes
# ubuntu: 24.04
# build: control docs/testing/1.3.0-rollouts/daemon/helpers/VROLL-002/control.patch
#
# VROLL-002 on 1.3.1 with the check of 1.2.12 as it is: everything with the product, the wrong numbers of (5), and case (a) with
# the control. control.patch is the one of 1.2.12 and one step more. Since 1.3.1 a version that has answered nothing well doesn't
# pass its trial, and the trial fails after 10 minutes. So the old patch no longer makes a trial that never fails: on 1.3.1 the bad
# version stayed on trial, 0 of 9,100 GETs failed, (1)a read PASS and the control did not hold (laptop, 2026-12-30). Here its
# trial passes after ten seconds, as it did in that build before, and (1), (2) and (3) of (a) fail again.
set -euo pipefail
root=$(cd "$(dirname "$0")/../../../../../.." && pwd)
check=$root/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002
export PATH=$PATH:/usr/sbin PYTHONDONTWRITEBYTECODE=1
unset CASES STABLE WINDOW DEPLOYS PARTS STEPS
mkdir -p "$RECORD_OUT"
bash "$(dirname "$0")/../VROLL5A-1/buildx.sh"
product=0 others=0 control=0
bash "$check/run.sh" "$NCA_BIN" "$RECORD_OUT/product" product || product=1
python3 "$check/judge.py" "$RECORD_OUT/product" others >"$RECORD_OUT/product/others.txt" || others=1
tail -n 1 "$RECORD_OUT/product/others.txt"
bash "$check/run.sh" "${NCA_BIN_control:?no control build}" "$RECORD_OUT/control" control || control=1
echo "product: $product, wrong numbers: $others, control: $control (0: as it has to be)"
[ "$product" = 0 ] && [ "$others" = 0 ] && [ "$control" = 0 ]
