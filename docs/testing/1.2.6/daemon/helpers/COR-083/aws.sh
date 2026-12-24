#!/usr/bin/env bash
# COR-083 on a test machine: the 1.2.2 check on a cluster enrolled with `nca setup`, then its control.
# minutes: 60
# build: control docs/testing/1.2.2-backlog/helpers/COR-083/forward-client-xff.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor083 172.31.244
enroll=$(adapted "$OLD/COR-083/enroll.sh") || exit 1
product=$NCA_BIN
p=$RECORD_OUT/product c=$RECORD_OUT/control
# Since 1.2.2's #298 each ingress probes the other machines' gateways on port 80 once a second
# (machine::reach). run.py's capture counts every source of a SYN to port 80, so those are left out.
sed 's/sources = collections.Counter(k\[0\] for k in have)$/sources = collections.Counter(k[0] for k in have if not (k[0].startswith("100.64.") and k[3] == 80))/' \
    "$OLD/COR-083/run.py" >"$OLD/COR-083/run.aws.py"
grep -q 'startswith("100.64.")' "$OLD/COR-083/run.aws.py" || exit 1
sed 's#"$HERE/run.py"#"$HERE/run.aws.py"#' "$OLD/COR-083/run.sh" >"$OLD/COR-083/run.aws.sh"
round "$p" "$product" "$enroll" bash "$OLD/COR-083/run.aws.sh" "$p"
lines "$p/run.log"
verdict "product: every check of run.py (400 of 400)" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
printf 'NOT OBSERVED "appended after any value the client sent": the client value is replaced (verdict on record PARTIAL_PASS)\n'
round "$c" "$NCA_BIN_control" "$enroll" bash "$OLD/COR-083/run.aws.sh" "$c"
as_control "$c"
lines "$c/run.log"
verdict "control: a client X-Forwarded-For passed through fails 200 of 400" "$(has '200 of 400' "$c/run.log")" "$(grep -a '200 of 400' "$c/run.log" | head -n 1)"
finish
