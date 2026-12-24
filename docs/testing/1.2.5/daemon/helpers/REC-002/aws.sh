#!/usr/bin/env bash
# REC-002 on a test machine (scripts/aws/check): the product, then the control, which must fail step 2.
# It ends as final/check.py ends for the product. final/EXPECTED.md names the comparisons known not to hold,
# so read the list of failures before you call the record failed.
# minutes: 60
# timed: yes
# build: patch docs/testing/1.2.5/daemon/helpers/REC-002/patch-build.patch
# build: control docs/testing/1.2.5/daemon/helpers/REC-002/patch-build-with-layout-rename.patch
set -euo pipefail
run=$(dirname "$0")/final/run.sh
product=0
bash "$run" product "$RECORD_OUT/product" "$NCA_BIN" "$NCA_BIN_patch" || product=$?
bash "$run" down
if bash "$run" control "$RECORD_OUT/control" "$NCA_BIN" "$NCA_BIN_control"; then echo "the control passed"; exit 1; fi
bash "$run" down
grep -q 'FAIL step 2: every machine runs the patch build' "$RECORD_OUT/control/check.log" ||
    { echo "the control failed for another reason than its build"; exit 1; }
echo "the control failed step 2, as it must; product: $(grep '^SUMMARY' "$RECORD_OUT/product/check.log")"
exit "$product"
