#!/usr/bin/env bash
# The time a fixture container takes from `docker kill -s TERM` to its exit, alone on machine m1 of a running cluster
# (LIVE_PREFIX, LIVE_SUBNET_PREFIX as for run.sh). A: the fixture of check.py. B: one `wait` on one `sleep`.
# Twelve starts of each, killed 0.37, 1.37 and 2.37 s after the start. Prints one line per variant and the load.
IMG=${LIVE_SUBNET_PREFIX:?}.29:5000/live/busybox:stable
M=${LIVE_PREFIX:?}-m1
A='trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
B='trap "exit 0" TERM; sleep 86400 & wait'
uptime
for v in A B; do
  eval "cmd=\$$v"
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    docker exec "$M" sh -c "docker run -d --name c38fx-$v-$i $IMG sh -c '$cmd' >/dev/null; sleep $(( (i % 3) )).37; s=\$(date +%s.%N); docker kill -s TERM c38fx-$v-$i >/dev/null; docker wait c38fx-$v-$i >/dev/null; e=\$(date +%s.%N); echo \"$v \$(awk \"BEGIN{print \$e - \$s}\")\"; docker rm c38fx-$v-$i >/dev/null"
  done
done | sort | awk '{a[$1]=a[$1]" "substr($2,1,5)} END{for(k in a) print k": "a[k]}'
uptime
