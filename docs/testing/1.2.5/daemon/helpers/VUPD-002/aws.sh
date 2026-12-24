#!/usr/bin/env bash
# VUPD-002 on a test machine (scripts/aws/check): part 1 with the product as shipped, then the main cluster
# beside the control's, then the outage. The other builds look for an update every 60 s.
# minutes: 100
# timed: yes
# judged: no
# build: a docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch
# build: b docs/testing/1.2.4/daemon/helpers/shared/final/patches/B.patch
# build: a60 docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: b60 docs/testing/1.2.4/daemon/helpers/shared/final/patches/B.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: c60 docs/testing/1.2.4/daemon/helpers/shared/final/patches/C.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: noperiodic docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/noperiodic60.patch
set -euo pipefail
here=docs/testing/1.2.4/daemon/helpers/VUPD-002/final
source "$here/../../shared/final/aws.sh"
source docs/testing/1.2.5/daemon/helpers/VUPD-001/merged.sh
export RES=$RECORD_OUT/results SHIPPED=$NCA_BIN
# The fixture brings each cluster up with release-A as its source.
releases
mine=~/nca127/rel/f-u2
own_key "$NCA_BIN_a60" $mine/A60
own_key "$NCA_BIN_b60" $mine/B60
own_key "$NCA_BIN_c60" $mine/C60
own_key "$NCA_BIN_noperiodic" $mine/A60-noperiodic
bash "$here/releases.sh" sign
bash "$here/part1.sh"
bash "$here/control.sh" >"$RECORD_OUT/control.log" 2>&1 &
control=$!
main=0
bash "$here/main.sh" || main=$?
wait "$control" || { tail -30 "$RECORD_OUT/control.log"; echo "the control did not run to its end"; exit 1; }
[ "$main" = 0 ] || exit "$main"
bash "$here/outage.sh"
python3 -I "$here/analyze.py" all "$RES" | tee "$RECORD_OUT/analysis.log"
