#!/usr/bin/env bash
# SEC-022: three sets and one rotation of each, values through standard input only.
#   loop.sh local     through the local socket of m1: docker exec -i m1 nca secret set ...
#   loop.sh remote    from this host through the context "remote" (https to m2:7400)
# Needs W (work directory with `needles`), LIVE_PREFIX, NCA_HOST_BIN; HOME is set by the caller for
# remote. Rotation is a second set with a new value: 1.2 has no rotate action. The values are shell
# variables (not exported) and reach the CLI through a pipe made by the printf builtin.
set -u
mode=$1
declare -A V
while read -r k v; do V[$k]=$v; done <"$W/needles"
mkdir -p "$W/out"
for step in set rotate; do
	if [ "$step" = set ]; then p=S; else p=R; fi
	for i in 1 2 3; do
		out=$W/out/$mode-$step-$i.txt
		echo "$mode-$step-$i start $EPOCHREALTIME" >>"$W/calls.txt"
		if [ "$mode" = local ]; then
			printf '%s\n' "${V[L$p$i]}" | docker exec -i "$LIVE_PREFIX-m1" "${LOCAL_BIN:-nca}" --json secret set "sec022-l$i" --value-stdin >"$out" 2>&1
		else
			printf '%s\n' "${V[R$p$i]}" | "$NCA_HOST_BIN" --json --context remote secret set "sec022-r$i" --value-stdin >"$out" 2>&1
		fi
		echo "exit $?" >>"$out"
		echo "$mode-$step-$i end $EPOCHREALTIME" >>"$W/calls.txt"
	done
done
