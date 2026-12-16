#!/usr/bin/env bash
# SEC-022: a value given as an argument on purpose (10 shapes, values X1..X10), by the CLI of this host
# (context remote) and by the CLI inside m1. Standard input is empty, so a CLI that accepted the argument
# and went on would fail differently. stdout and stderr are kept apart; nothing here prints a value.
set -u
declare -A V
while read -r k v; do V[$k]=$v; done <"$W/needles"
mkdir -p "$W/out"
n=sec022-x
case_run() {   # case_run MODE NUMBER ENV_ASSIGN ARGS...   (ARGS may use @V@ for the value)
	local mode=$1 num=$2 envv=$3; shift 3
	local args=() a
	for a in "$@"; do args+=("${a//@V@/${V[X$num]}}"); done
	local o=$W/out/refuse-$mode-$num assign=()
	if [ -n "$envv" ]; then assign=("${envv//@V@/${V[X$num]}}"); fi
	if [ "$mode" = local ]; then
		local dockerenv=()
		if [ -n "$envv" ]; then dockerenv=(-e "${assign[0]}"); fi
		docker exec -i "${dockerenv[@]}" "$LIVE_PREFIX-m1" nca "${args[@]}" </dev/null >"$o.out" 2>"$o.err"
	else
		env "${assign[@]}" "$NCA_HOST_BIN" --context remote "${args[@]}" </dev/null >"$o.out" 2>"$o.err"
	fi
	echo "$?" >"$o.code"
}
for mode in remote local; do
	case_run $mode 1 "" secret set $n @V@ --value-stdin
	case_run $mode 2 "" secret set $n --value-stdin @V@
	case_run $mode 3 "" secret set $n --value-stdin=@V@
	case_run $mode 4 "" secret set $n --value @V@
	case_run $mode 5 "" secret set $n --value=@V@
	case_run $mode 6 "" secret rotate $n @V@
	case_run $mode 7 "" secret set $n @V@
	case_run $mode 8 "" secret set $n --value-stdin -- @V@
	case_run $mode 9 "NCA_SECRET_VALUE=@V@" secret set $n --value-stdin
	case_run $mode 10 "" secret set -v @V@ $n
done
