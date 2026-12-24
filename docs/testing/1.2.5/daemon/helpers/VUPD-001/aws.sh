#!/usr/bin/env bash
# VUPD-001 on a test machine (scripts/aws/check): the update, then the same with the control as version A.
# minutes: 45
# timed: yes
# judged: no
# build: a docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch
# build: b docs/testing/1.2.4/daemon/helpers/shared/final/patches/B.patch
# build: control docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch docs/testing/1.2.4/daemon/helpers/VUPD-001/final/control.patch
set -euo pipefail
here=docs/testing/1.2.4/daemon/helpers/VUPD-001/final
source "$here/../../shared/final/aws.sh"
source docs/testing/1.2.5/daemon/helpers/VUPD-001/merged.sh
releases
own_key "$NCA_BIN_control" ~/nca127/rel/f-u1/A-control
for mode in main control; do
    OUT=$RECORD_OUT/$mode bash "$here/run.sh" "$mode"
    python3 -I "$here/analyze.py" "$RECORD_OUT/$mode" | tee "$RECORD_OUT/$mode/analysis.json"
done
