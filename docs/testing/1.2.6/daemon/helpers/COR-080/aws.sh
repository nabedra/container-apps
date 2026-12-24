#!/usr/bin/env bash
# COR-080 on a test machine: the 1.2.2 check on a cluster enrolled with `nca setup`, then its control.
# minutes: 60
# build: control docs/testing/1.2.2-backlog/helpers/COR-080/internal-as-true.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor080 172.31.253
enroll=$(adapted "$OLD/COR-080/enroll.sh") || exit 1
product=$NCA_BIN
p=$RECORD_OUT/product c=$RECORD_OUT/control
round "$p" "$product" "$enroll" bash "$OLD/COR-080/run.sh" "$p"
lines "$p/run.log"
verdict "product: every check of run.py, with no certificate authority reachable" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
round "$c" "$NCA_BIN_control" "$enroll" bash "$OLD/COR-080/run.sh" "$c"
as_control "$c"
lines "$c/run.log"
verdict "control: internal treated as true fails the a.test chain check" "$(has 'FAIL m1: a\.test handshake verified, chain ends' "$c/run.log")" "$(grep -a 'checks:' "$c/run.log" | tail -n 1)"
finish
