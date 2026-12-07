#!/usr/bin/env bash
# CON-009 live counterexample: delete a 6-replica pod mid-rollout racing a scale, then create it again.
export LIVE_PREFIX=bbt-del LIVE_SUBNET_PREFIX=172.31.247
source "$(dirname "$0")/lib.sh"
OUT=$OUT/con009${1:-}; mkdir -p "$OUT"; LOG=$OUT/driver.log
bp() { # IMAGE MARKER WITH_WORK REPLICAS
	local work=""
	[ "$3" = 1 ] && work=$(cat <<EOF
,{"name":"work","image":"$1","replicas":$4,"env":{"M":"$2"},"grace_period":"1s","placement":{"strategy":"spread"}}
EOF
)
	cat <<EOF
{"apps":[{"name":"c9","pods":[{"name":"keep","image":"busybox:stable","replicas":1,"command":["sh","-c","trap 'exit 0' TERM; while true; do sleep 1; done"]}$work]}]}
EOF
}
load
bp nginx:stable-alpine v1 1 6 > $OUT/v1.json; bp nginx:mainline-alpine v2 1 6 > $OUT/v2.json
bp x x 0 0 > $OUT/del.json; bp nginx:mainline-alpine v3 1 1 > $OUT/v3.json
apply $OUT/v1.json; wait_n 120 c9 work 6 && say "6 work containers running"
sleep 6
say "rollout: apply new image"; apply $OUT/v2.json
sleep 1
say "delete (prune of pod work, from m2) racing a scale to 7 (from m3)"
( nca_on m3 pod scale c9/work --replicas 7 > $OUT/scale.out 2>&1; echo "scale rc=$?" >> $OUT/scale.out ) &
T0=$(ts)
nca_on m2 blueprint apply /dev/null >/dev/null 2>&1
apply_on m2 $OUT/del.json --prune; say "delete rc=$? returned after $(echo "$(ts)-$T0"|bc)s"
TD=$(ts)
wait
say "racing scale: $(tr '\n' ' ' < $OUT/scale.out | cut -c1-300)"
say "late scale to 8: $(nca_on m1 pod scale c9/work --replicas 8 2>&1 | tr '\n' ' ' | cut -c1-200)"
say "pod get: $(nca_on m1 pod get c9/work 2>&1 | tr '\n' ' ' | cut -c1-200)"
gone=""
for i in $(seq 1 120); do
	n=$(containers_of c9 | grep -c " c9/work/")
	[ $((i % 4)) = 1 ] && say "t=$(echo "$(ts)-$TD"|bc|cut -c1-5)s containers of c9/work remaining: $n"
	[ "$n" = 0 ] && { gone=$(echo "$(ts)-$TD"|bc); break; }; sleep 0.5
done
say "all old containers removed after ${gone:-NEVER}s (bound: grace 1s + 30s = 31s)"
containers_of c9 > $OUT/remaining.txt; say "remaining c9 containers: $(wc -l < $OUT/remaining.txt)"
say "recreate pod work with 1 replica"; apply $OUT/v3.json
wait_n 90 c9 work 1; sleep 3
say "after recreate: $(pod_containers c9 work | tr '\n' ';')"
say "alloc rows: $(nca_on m1 pod get c9/work 2>&1 | python3 -c 'import json,sys;d=json.load(sys.stdin);print({k:d.get(k) for k in ("replicas","generation")})' 2>&1)"
say "events: $(nca_on m1 events list 2>/dev/null | python3 -c 'import json,sys;d=json.load(sys.stdin);print(len(d["items"]))' 2>&1)"
