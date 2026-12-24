#!/usr/bin/env bash
# COR-079 on a test machine: the 1.2.2 check on a cluster enrolled with `nca setup`, then its control.
# minutes: 50
# build: control docs/testing/1.2.2-backlog/helpers/COR-079/ingress-init-only.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor079 172.31.244
enroll=$(adapted "$OLD/COR-079/enroll.sh") || exit 1
product=$NCA_BIN
p=$RECORD_OUT/product c=$RECORD_OUT/control
round "$p" "$product" "$enroll" bash "$OLD/COR-079/run.sh" "$p"
lines "$p/run.log"
verdict "product: every check of run.py (200 of 200, the third machine serves nothing)" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
round "$c" "$NCA_BIN_control" "$enroll" bash "$OLD/COR-079/run.sh" "$c"
as_control "$c"
lines "$c/run.log"
verdict "control: ingress on the init machine only reaches 100 of 200" "$(has '\| *100 of 200' "$c/run.log")" "$(grep -a '100 of 200' "$c/run.log" | head -n 1)"
finish
