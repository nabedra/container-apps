#!/usr/bin/env bash
# COR-081 on a test machine: the 1.2.2 check on a cluster enrolled with `nca setup`, then its control.
# minutes: 60
# timed: yes
# build: control docs/testing/1.2.2-backlog/helpers/COR-081/every-allocated.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor081 172.31.244
enroll=$(adapted "$OLD/COR-079/enroll.sh") || exit 1
product=$NCA_BIN
p=$RECORD_OUT/product c=$RECORD_OUT/control
round "$p" "$product" "$enroll" bash "$OLD/COR-081/run.sh" "$p"
lines "$p/analyze.log"
verdict "product: the run completed" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
verdict "product: every check of analyze.py" "$(has '^analyze exit 0$' "$p/uptime.txt")" ""
round "$c" "$NCA_BIN_control" "$enroll" bash "$OLD/COR-081/run.sh" "$c"
as_control "$c"
lines "$c/analyze.log"
verdict "control: forwarding to every allocated pod fails the first toggle" "$(has '^FAIL m1: no request sent 5 s or more after a change' "$c/analyze.log")" "$(grep -a '^FAIL outside' "$c/analyze.log" | cut -c1-200)"
verdict "control: the run itself completed" "$(has '^run ended with 0$' "$c/uptime.txt")" ""
finish
