#!/usr/bin/env bash
# VUPD-003 on a test machine (scripts/aws/check): the nine bad releases and a good one, then case 1 on the
# build that checks no signature, which must install it.
# minutes: 45
# timed: yes
# build: a docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch
# build: b docs/testing/1.2.4/daemon/helpers/shared/final/patches/B.patch
# build: control docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch docs/testing/1.2.4/daemon/helpers/VUPD-003/final/control-no-signature.patch
set -euo pipefail
here=docs/testing/1.2.4/daemon/helpers/VUPD-003/final
source "$here/../../shared/final/aws.sh"
source docs/testing/1.2.5/daemon/helpers/VUPD-001/merged.sh
releases
own_key "$NCA_BIN_control" ~/nca127/rel/f-u3/A-nosig
cases=~/nca127/rel/f-u3/cases
bash "$here/make_cases.sh"
bash "$here/search.sh" >"$RECORD_OUT/search.log" 2>&1
bash "$here/run.sh" main "$RECORD_OUT/main"
bash "$here/run.sh" control "$RECORD_OUT/control" ~/nca127/rel/f-u3/A-nosig
product=0
python3 -I "$here/evaluate.py" "$RECORD_OUT/main" $cases --good | tee "$RECORD_OUT/main.log" || product=$?
if python3 -I "$here/evaluate.py" "$RECORD_OUT/control" $cases --cases c1; then echo "the control passed"; exit 1; fi
exit "$product"
