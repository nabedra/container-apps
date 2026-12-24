#!/usr/bin/env bash
# FT-026 on a test machine: the 1.2.2 check on five Docker machines enrolled with `nca setup`, then
# its control (the 1.2.2 mutant, ported to 1.2.5).
# minutes: 80
# build: control docs/testing/1.2.6/daemon/helpers/FT-026/empty-config-without-voter.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-ft026 172.31.252
up=$(adapted "$OLD/FT-026/up.sh") || exit 1
product=$NCA_BIN p=$RECORD_OUT/product c=$RECORD_OUT/control
five() { # out binary mode
    mkdir -p "$1"
    export NCA_BIN=$2
    bash "$up" --clean >/dev/null 2>&1
    mkdir -p "$LIVE_WORK"
    if timeout 900 bash "$up" "$1/up.log"; then MODE=$3 timeout 2400 bash "$OLD/FT-026/run.sh" "$1"; else tail -n 20 "$1/up.log"; fi
    bash "$up" --clean >/dev/null 2>&1
}
five "$p" "$product" full
grep -a '^RESULT' "$p/analysis.txt"
verdict "product: every check of analyse.py (R1..)" "$(has '^RESULT: all checks hold' "$p/analysis.txt")" "$(grep -a '^RESULT' "$p/analysis.txt")"
five "$c" "$NCA_BIN_control" control
as_control "$c"
grep -a '^RESULT' "$c/analysis.txt"
verdict "control: an empty configuration while no voter answered fails R1" "$(has '^RESULT: failed:.*R1' "$c/analysis.txt")" "$(grep -a '^RESULT' "$c/analysis.txt" | cut -c1-200)"
finish
