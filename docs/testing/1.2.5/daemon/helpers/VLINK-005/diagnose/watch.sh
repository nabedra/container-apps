#!/usr/bin/env bash
# Runs inside m1. Once a second: the pods of `web` and the cluster's status (leader) as `nca` prints
# them, one JSON line. `asked` is when it asked, `t` when both answers were there.
#   watch.sh OUTFILE
out=$1
while :; do
    asked=$EPOCHREALTIME
    pods=$(timeout 10 nca --json app pods web 2>&1 | tr -d '\n')
    status=$(timeout 10 nca --json cluster status 2>&1 | tr -d '\n')
    case $pods in '{'* | '['*) ;; *) pods="\"$(tr -d '"\\' <<<"$pods")\"" ;; esac
    case $status in '{'*) ;; *) status="\"$(tr -d '"\\' <<<"$status")\"" ;; esac
    printf '{"asked": %s, "t": %s, "pods": %s, "cluster": %s}\n' "$asked" "$EPOCHREALTIME" "$pods" "$status" >>"$out"
    sleep 1
done
