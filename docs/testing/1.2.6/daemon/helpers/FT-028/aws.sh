#!/usr/bin/env bash
# FT-028 on a test machine: the 1.2.2 check on four Docker machines enrolled with `nca setup` (quiet
# part, 5 crash repetitions, the cut and the return reported apart), then its control (the 1.2.2
# mutant, ported to 1.2.5).
# minutes: 110
# timed: yes
# build: control docs/testing/1.2.6/daemon/helpers/FT-028/no-upstream-failure-handling.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-ft028 172.31.251
product=$NCA_BIN p=$RECORD_OUT/product c=$RECORD_OUT/control
round "$p" "$product" live timeout 3600 bash "$OLD/FT-028/run.sh" "$p" product
grep -a RESULT "$p/analyse.log" "$p/extra.log" | cut -c1-300
for n in 1 2 3 4 5; do
    verdict "product: crash repetition $n, no failure later than 10 s" "$(has "^RESULT crash-$n: PASS" "$p/analyse.log")" ""
done
grep -a '^{' "$p/analyse.log" | cut -c1-300
round "$c" "$NCA_BIN_control" live timeout 900 bash "$OLD/FT-028/run.sh" "$c" control
as_control "$c"
grep -a RESULT "$c/analyse.log" | cut -c1-300
verdict "control: without failure handling, failures later than 10 s" "$(has '"late": [1-9]' "$c/analyse.log")" "$(grep -a '^{' "$c/analyse.log" | cut -c1-200)"
finish
