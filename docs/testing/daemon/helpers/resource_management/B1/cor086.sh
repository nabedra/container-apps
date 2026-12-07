#!/usr/bin/env bash
# COR-086: ephemeral and memory volumes start empty (live). Usage: cor086.sh [outdir-suffix]
export LIVE_PREFIX=bbt-del LIVE_SUBNET_PREFIX=172.31.247
source "$(dirname "$0")/lib.sh"
OUT=$OUT/cor086${1:-}; mkdir -p "$OUT"; LOG=$OUT/driver.log
bp() { cat <<EOF
{"apps":[{"name":"e86",
 "volumes":[{"name":"scr","type":"ephemeral","scope":"pod"},{"name":"mem","type":"memory","size":"64Mi"}],
 "pods":[{"name":"p","image":"busybox:stable","replicas":1,"env":{"GEN":"$1"},
  "mounts":[{"volume":"scr","path":"/scr"},{"volume":"mem","path":"/mem"}],
  "liveness":{"type":"exec","command":["sh","-c","test ! -f /mem/die"],"interval":"2s","timeout":"1s","retries":2},
  "command":["sh","-c","trap 'exit 0' TERM; while true; do sleep 1; done"],"grace_period":"2s"}]}]}
EOF
}
cid() { pod_containers e86 p | awk '{print $1, $2}'; }   # machine, container
info() { # label
	local l m c; l=$(pod_containers e86 p | head -1); m=${l%% *}; c=$(echo "$l" | awk '{print $2}')
	say "$1: machine=$m container=$c generation=$(mx $m docker inspect -f '{{index .Config.Labels "nca.generation"}}' $c) restarts=$(mx $m docker inspect -f '{{.RestartCount}} started={{.State.StartedAt}}' $c)"
	say "$1: /scr=[$(pod_exec e86 p 0 ls /scr | tr '\n' ' ')] /mem=[$(pod_exec e86 p 0 ls /mem | tr '\n' ' ')]"
	say "$1: host _ephemeral: $(mx $m sh -c "ls $VOL/_ephemeral/e86 2>&1" | tr '\n' ' ')"
}
load
bp A > $OUT/bpA.json; bp B > $OUT/bpB.json
apply $OUT/bpA.json; wait_n 90 e86 p 1 || say WARN no container
sleep 5
M=$(pod_containers e86 p | head -1 | cut -d' ' -f1)
info gen-A-start
pod_exec e86 p 0 sh -c 'echo scratch-data > /scr/marker; echo mem-data > /mem/marker'
say "wrote markers; mount of /mem: $(pod_exec e86 p 0 sh -c 'df -k /mem | tail -1; mount | grep " /mem "')"
say "host files named marker under $VOL: [$(mx $M sh -c "find $VOL -name marker | tr '\n' ' '")]"
say "-- liveness restart"
OLDC=$(pod_containers e86 p | head -1 | awk '{print $2}')
pod_exec e86 p 0 touch /mem/die; t0=$(ts)
for i in $(seq 1 60); do n=$(pod_containers e86 p | head -1 | awk '{print $2}'); [ -n "$n" ] && [ "$n" != "$OLDC" ] && break; sleep 1; done
say "container changed after $(echo "$(ts)-$t0"|bc)s (old=$OLDC new=$n)"
sleep 4
info after-liveness-restart
say "-- roll new generation"
OLDEPH=$(mx $M sh -c "ls $VOL/_ephemeral/e86 | tr '\n' ' '")
pod_exec e86 p 0 sh -c 'echo scratch-data2 > /scr/marker2; echo mem2 > /mem/marker2' 
apply $OUT/bpB.json; t0=$(ts)
for i in $(seq 1 90); do n2=$(pod_containers e86 p | head -1 | awk '{print $2}'); [ -n "$n2" ] && [ "$n2" != "$n" ] && break; sleep 1; done
say "new generation container after $(echo "$(ts)-$t0"|bc)s"
sleep 4
M2=$(pod_containers e86 p | head -1 | cut -d' ' -f1); M=$M2
info gen-B
say "old ephemeral dirs before roll: $OLDEPH"
for i in $(seq 1 70); do cur=$(mx $M sh -c "ls $VOL/_ephemeral/e86 | tr '\n' ' '"); echo "$cur" | grep -q "$(echo $OLDEPH | awk '{print $1}')" || break; sleep 1; done
say "old ephemeral dir gone after $(echo "$(ts)-$t0"|bc)s from apply; listing now: $cur"
say "-- memory limit"
say "write 65 MiB: $(pod_exec e86 p 0 sh -c 'dd if=/dev/zero of=/mem/big bs=1M count=65 2>&1; echo rc=$?' | tr '\n' ' ')"
say "write 60 MiB first: $(pod_exec e86 p 0 sh -c 'rm -f /mem/big; dd if=/dev/zero of=/mem/ok bs=1M count=60 2>&1 | tail -1; df -k /mem | tail -1' | tr '\n' ' ')"
say "host files named big/ok under $VOL: [$(mx $M sh -c "find $VOL -name big -o -name ok | tr '\n' ' '")]"
