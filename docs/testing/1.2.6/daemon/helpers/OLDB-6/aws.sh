#!/usr/bin/env bash
# minutes: 45
# timed: yes
# build: control docs/testing/1.2.6/daemon/helpers/REC-019/post-only-on-change.patch
# judged: no
# A SMOKE run, not a record: nothing here is counted. It shows that the parts of the older records' checks come
# up on 1.2.6. Removed again after the run.

sed -e 's/^round product .*/round product "$PRODUCT" "n1 a1 c1 e1 f1" "$OUT\/product"/' \
    -e 's/^round mutant .*/round mutant "$HOME\/nca123\/rel\/mut-REC-019" "a1 e1" "$OUT\/control"/' \
    docs/testing/1.2.6/daemon/helpers/REC-019/aws.sh >"$HOME/rec019-smoke.sh"
echo "control: $("$NCA_BIN_control" --version)"
bash "$HOME/rec019-smoke.sh"
