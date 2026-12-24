#!/usr/bin/env bash
# COR-083 on a test machine: the 1.2.2 check on a cluster of 1.2.6, then its control.
# minutes: 60
# build: control docs/testing/1.2.6/daemon/helpers/COR-083/forward-client-xff.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor083 172.31.244
enroll=$OLD/COR-083/enroll.sh
product=$NCA_BIN
p=$RECORD_OUT/product c=$RECORD_OUT/control
round "$p" "$product" "$enroll" bash "$OLD/COR-083/run.sh" "$p"
lines "$p/run.log"
verdict "product: every check of run.py (400 of 400)" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
printf 'NOT MET "appended after any value the client sent": the client value is dropped (READINGS: best verdict PARTIAL_PASS)\n'
round "$c" "$NCA_BIN_control" "$enroll" bash "$OLD/COR-083/run.sh" "$c"
as_control "$c"
lines "$c/run.log"
verdict "control: a client X-Forwarded-For passed through fails 200 of 400" "$(has '200 of 400' "$c/run.log")" "$(grep -a '200 of 400' "$c/run.log" | head -n 1)"
finish
