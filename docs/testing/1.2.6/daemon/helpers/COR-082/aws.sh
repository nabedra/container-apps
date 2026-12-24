#!/usr/bin/env bash
# COR-082 on a test machine: the 1.2.2 check on a cluster enrolled with `nca setup`, then its control.
# minutes: 60
# timed: yes
# build: control docs/testing/1.2.2-backlog/helpers/COR-082/sigkill-at-once.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor082 172.31.253
enroll=$(adapted "$OLD/COR-082/enroll.sh") || exit 1
product=$NCA_BIN
p=$RECORD_OUT/product c=$RECORD_OUT/control
# Reading (EXPECTED.md): a rollout now takes about 11 s, so "an update plus 30 s" at 100 requests a
# second ends near 5,600 and the row also asks for 6,000. The load goes on for 40 s after the rollout.
sed 's/^POST_S = 30\.0$/POST_S = 40.0/' "$OLD/COR-082/run.py" >"$OLD/COR-082/run.aws.py"
grep -q '^POST_S = 40' "$OLD/COR-082/run.aws.py" || exit 1
sed 's#"$HERE/run.py"#"$HERE/run.aws.py"#' "$OLD/COR-082/run.sh" >"$OLD/COR-082/run.aws.sh"
round "$p" "$product" "$enroll" bash "$OLD/COR-082/run.aws.sh" "$p"
lines "$p/run.log"
verdict "product: 3 updates, every check of run.py" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
round "$c" "$NCA_BIN_control" "$enroll" bash "$OLD/COR-082/run.aws.sh" "$c" --control --runs 1
lines "$c/run.log"
verdict "control: stopping old pods at once gives at least 1 failed request" "$(has '^run exit 0$' "$c/uptime.txt")" "$(grep -a 'control: at least 1' "$c/run.log" | head -n 1)"
finish
