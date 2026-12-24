#!/usr/bin/env bash
# VUPD-004 on a test machine (scripts/aws/check): the four scenarios, then (1) on the build without the guard.
# minutes: 75
# timed: yes
# judged: no
# build: a docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch
# build: b docs/testing/1.2.4/daemon/helpers/shared/final/patches/B.patch
# build: noguard docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch docs/testing/1.2.4/daemon/helpers/VUPD-004/noguard.patch
set -euo pipefail
here=docs/testing/1.2.4/daemon/helpers/VUPD-004
source "$here/../shared/final/aws.sh"
source docs/testing/1.2.5/daemon/helpers/VUPD-001/merged.sh
releases
own_key "$NCA_BIN_noguard" ~/nca127/rel/f-u4/A-noguard
export RESULTS=$RECORD_OUT/results
bash "$here/final/run.sh" releases 1 2 3 4 control
for name in s1 s2 s3 s4 control; do
    ! grep -H ABORT "$RESULTS/$name/marks.txt" || exit 1
    python3 -I "$here/analyze.py" "$RESULTS/$name" | tee "$RESULTS/$name/analysis.log"
done
