#!/usr/bin/env bash
# minutes: 45
# timed: yes
# build: control docs/testing/1.2.5/daemon/helpers/VSET-001/final/control.patch
# VSET-001: the 1.2.5 check on the product and its control, judged by judge.py. Then one extra step, part of
# no sentence: what `nca setup` does without `nft`, the nearest thing 1.2.6 has to "`wg` missing".
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
OLD=docs/testing/1.2.5/daemon/helpers/VSET-001/final
export VSET_OUT=$OUT
for mode in check control; do
    binary=$NCA_BIN
    [ "$mode" = check ] || binary=$NCA_BIN_control
    timeout 1500 bash "$OLD/run.sh" "$mode" "$binary" </dev/null
    echo "the check ($mode) exited $?"
    sleep 2
    cp "$HOME/nca127/live-nca-s1/transcript-$mode.txt" "$OUT/"
done
export FIX_PREFIX=nca-s1x FIX_SUBNET=172.31.162 FIX_WORK=$HOME/nca127/live-nca-s1x
fx() { bash docs/testing/1.2.5/daemon/helpers/shared/cluster.sh "$@"; }
{
    fx machines 1 --binary "$NCA_BIN"
    fx hide m1 nft
    fx residue m1 >"$HOME/s1x.before"
    fx mx m1 nca setup </dev/null
    echo "EXTRA nca setup without nft exited $?"
    fx residue m1 >"$HOME/s1x.after"
    diff "$HOME/s1x.before" "$HOME/s1x.after" && echo "EXTRA nothing differs from before"
    fx down
} 2>&1 | sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g' | tee "$OUT/extra-without-nft.txt"
python3 -B "$HELPERS/VSET-001/judge.py" "$OUT"
