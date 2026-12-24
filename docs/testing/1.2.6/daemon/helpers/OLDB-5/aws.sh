#!/usr/bin/env bash
# minutes: 75
# timed: yes
# build: a 5deee38c
# build: control 18f095c6a
# build: a60 ae97a0c38
# build: noperiodic 6da373798
# build: nosig 0915bef12
# build: noguard 00d8da08b
# build: inplace 6bb89418c
# build: a_faults 98562bdca
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: control_next docs/testing/1.2.4/daemon/helpers/VUPD-001/final/control.patch
# judged: no
# A SMOKE run, not a record: nothing here is counted. It shows that the parts of the older records' checks come
# up on 1.2.6. Removed again after the run.

ROOT_DIR=$PWD
. docs/testing/1.2.6/daemon/helpers/shared-older/vupd.sh
echo "product $("$PRODUCT" --version)"
for b in a control a60 noperiodic nosig noguard inplace a_faults b_next control_next; do
    one=NCA_BIN_$b; echo "build $b: $("${!one}" --version)"
done
for leg in from125 to127; do
    clean
    dir=$(python3 -B docs/testing/1.2.6/daemon/helpers/shared-older/vupd.py VUPD-001 "$leg") || exit 1
    sed -i 's/^for mode in main control; do$/for mode in main; do/' "$dir/VUPD-001/aws.sh"
    mkdir -p "$OUT/$leg"
    (
        if [ $leg = from125 ]; then
            export NCA_BIN=$NCA_BIN_a NCA_BIN_b=$PRODUCT
        else
            export NCA_BIN=$PRODUCT NCA_BIN_a=$PRODUCT NCA_BIN_b=$NCA_BIN_b_next NCA_BIN_control=$NCA_BIN_control_next
        fi
        export RECORD_OUT=$OUT/$leg
        bash "$dir/VUPD-001/aws.sh" >"$OUT/$leg/run.log" 2>&1
    )
    echo "RESULT leg $leg exit $?"
    tail -n 5 "$OUT/$leg/run.log" | cut -c1-300
    head -c 3500 "$OUT/$leg/main/analysis.json" 2>/dev/null; echo
done
echo "=== the releases of VUPD-003 and VUPD-004, second leg"
clean
for r in VUPD-003 VUPD-004; do
    dir=$(python3 -B docs/testing/1.2.6/daemon/helpers/shared-older/vupd.py $r to127)
    (
        export NCA_BIN=$PRODUCT NCA_BIN_a=$PRODUCT NCA_BIN_b=$NCA_BIN_b_next
        set -e
        . "$dir/shared/final/aws.sh"
        releases
        if [ $r = VUPD-003 ]; then
            bash "$dir/$r/final/make_cases.sh" >"$OUT/cases.log" 2>&1 && echo "VUPD-003 cases: $(ls ~/nca127/rel/f-u3/cases | tr '\n' ' ')"
        else
            RESULTS=$OUT/u4 bash "$dir/$r/final/run.sh" releases >"$OUT/u4.log" 2>&1 && echo "VUPD-004 failing releases signed"
        fi
    )
    echo "$r releases exit $?"
done
clean
