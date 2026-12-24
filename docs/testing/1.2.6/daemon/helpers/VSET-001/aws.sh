#!/usr/bin/env bash
# minutes: 45
# timed: yes
# build: control docs/testing/1.2.5/daemon/helpers/VSET-001/final/control.patch
# VSET-001: the 1.2.5 check on the product and its control, judged by judge.py. run.sh beside this file is the
# 1.2.5 one with `nft` in the place of `wg` in (3), as the reading has it.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
export VSET_OUT=$OUT
for mode in check control; do
    binary=$NCA_BIN
    [ "$mode" = check ] || binary=$NCA_BIN_control
    timeout 1500 bash "$HELPERS/VSET-001/run.sh" "$mode" "$binary" </dev/null
    echo "the check ($mode) exited $?"
    sleep 2
    cp "$HOME/nca127/live-nca-s1/transcript-$mode.txt" "$OUT/"
done
python3 -B "$HELPERS/VSET-001/judge.py" "$OUT"
