#!/usr/bin/env bash
# minutes: 70
# timed: yes
# build: control docs/testing/1.2.6/daemon/helpers/REC-019/post-only-on-change-125.patch
# REC-019: the 1.2.2 setup.py and check.py on three machines made by up.sh here, on the product and then on
# the control. The cut of "(a) while cut off" is the one of the voters' traffic (acutp), as the record's
# rerun read it. check.py speaks to the proxy container of 1.2.5; its 1.2.6 faults wait for the reading.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
export LIVE_PREFIX=nca-bl-rec019 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t10 PY=python3
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
OLD=docs/testing/1.2.2-backlog/helpers/REC-019
PRODUCT=$NCA_BIN
install -m 755 "$NCA_BIN_control" "$HOME/nca123/rel/mut-REC-019"

round() { # MODE BINARY PLAN DIR
    mkdir -p "$4"
    NCA_BIN=$2 bash "$HELPERS/REC-019/up.sh" "$4/up.log" </dev/null || { tail -5 "$4/up.log"; return 2; }
    FRESH=1 timeout 600 python3 -B "$OLD/setup.py" "$4" >"$4/setup.log" 2>&1 || { tail -5 "$4/setup.log"; return 2; }
    NCA_BIN=$2 SKIP_UP=1 REC019_PLAN=$3 timeout 1800 bash "$OLD/run.sh" "$1" "$4" </dev/null
}
round product "$PRODUCT" "a1 a2 a3 b1 b2 b3 c1 c2 c3 acutp1 e1 f1 d1 d2 d3" "$OUT/product"
echo "the check on the product exited $?"
NCA_BIN=$PRODUCT bash "$HELPERS/REC-019/up.sh" "$OUT/down.log" clean >/dev/null 2>&1
round mutant "$HOME/nca123/rel/mut-REC-019" "a1 a2 a3 e1 b1" "$OUT/control"
echo "the check on the control exited $?"
bash "$HELPERS/REC-019/up.sh" "$OUT/down.log" clean >/dev/null 2>&1
python3 -B "$HELPERS/REC-019/judge.py" "$OUT"
