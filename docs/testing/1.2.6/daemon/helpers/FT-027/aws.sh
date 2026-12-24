#!/usr/bin/env bash
# FT-027 on a test machine: the 1.2.2 check on three Docker machines enrolled with `nca setup`.
# The record names no control; run.py and analyse.py carry their own.
# minutes: 70
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-ft027 172.31.244
enroll=$(adapted "$OLD/FT-027/enroll.sh") || exit 1
p=$RECORD_OUT/product
round "$p" "$NCA_BIN" "$enroll" bash "$OLD/FT-027/run.sh" "$p"
a=$p/analyse.stdout
grep -aE -- '-> (PASS|FAIL)' "$a" | cut -c1-400
verdict "product: the run completed" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
whole=$(grep -acE '^WHOLE .*-> PASS' "$a")
judged=$(grep -acE -- '-> FAIL( \{|$)' "$a")
[ "$whole" -ge 2 ] && [ "$judged" = 0 ]
verdict "product: m2 requests and m2 configuration in every window" "$?" "$whole whole-run lines pass, $judged judged lines fail"
finish
