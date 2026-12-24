#!/usr/bin/env bash
# minutes: 25
# timed: yes
# judged: no
# build: head 6cbaf645c
# A SMOKE run, not a record: fault (f) of REC-019 on the head of release/1.2.6, which ends a process that does
# not answer. Removed again after the run.
export NCA_BIN=$NCA_BIN_head
echo "head: $("$NCA_BIN" --version) $(sha256sum "$NCA_BIN" | cut -c1-16)"
sed -e 's/^round product .*/round product "$PRODUCT" "n1 f1" "$OUT\/product"/' \
    -e '/^round mutant /d' -e '/mut-REC-019/d' \
    docs/testing/1.2.6/daemon/helpers/REC-019/aws.sh >"$HOME/rec019-smoke.sh"
bash "$HOME/rec019-smoke.sh"
