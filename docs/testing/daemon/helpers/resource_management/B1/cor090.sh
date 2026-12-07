#!/usr/bin/env bash
# COR-090: retain decides whether data outlives deletion (live, 3 machines).
export LIVE_PREFIX=bbt-del LIVE_SUBNET_PREFIX=172.31.247
source "$(dirname "$0")/lib.sh"
OUT=$OUT/cor090; mkdir -p "$OUT"; LOG=$OUT/driver.log
bp() { cat <<EOF
{"apps":[{"name":"r90","placement":{"strategy":"spread","distinct_machines":true},
 "volumes":[{"name":"keep","type":"persistent","scope":"app","retain":true},
            {"name":"drop","type":"persistent","scope":"app","retain":false},
            {"name":"other","type":"persistent","scope":"app","retain":true}],
 "pods":[{"name":"w","image":"busybox:stable","replicas":3,
  "mounts":[{"volume":"keep","path":"/keep"},{"volume":"drop","path":"/drop"},{"volume":"other","path":"/other"}],
  "command":["sh","-c","trap 'exit 0' TERM; echo keep: \$(ls /keep) drop: \$(ls /drop) > /tmp/seen; [ -e /keep/f-\$HOSTNAME ] || echo keep-\$HOSTNAME > /keep/f-\$HOSTNAME; [ -e /drop/f-\$HOSTNAME ] || echo drop-\$HOSTNAME > /drop/f-\$HOSTNAME; echo other > /other/o-\$HOSTNAME; echo ready > /tmp/up; while true; do sleep 1; done"],
  "grace_period":"2s"}]}]}
EOF
}
snap() { # label: dir listing + sha256 on each machine
	local m v
	for m in m1 m2 m3; do for v in keep drop other; do
		echo "$1 $m $v: $(mx $m sh -c "ls $VOL/r90/$v 2>&1 | tr '\n' ' '; (cd $VOL/r90/$v 2>/dev/null && sha256sum * 2>/dev/null | sha256sum | cut -c1-16)" | tr '\n' ' ')"
	done; done
}
load
bp > "$OUT/bp.json"
say "apply"; apply "$OUT/bp.json" || { say "APPLY FAILED"; exit 1; }
wait_n 120 r90 w 3 || say "WARN: not 3 containers"
sleep 8
snap before | tee "$OUT/before.txt"
nca_on m1 volumes list --app r90 > "$OUT/vol-before.json"
say "delete app"
t0=$(ts); nca_on m1 app delete r90 >>"$LOG"; say "delete acked after $(echo "$(ts) - $t0" | bc)s"
t0=$(ts)
gone=""
for i in $(seq 1 70); do
	d=0; for m in m1 m2 m3; do mx $m test -e $VOL/r90/drop && d=$((d+1)); done
	if [ $d -eq 0 ] && [ -z "$gone" ]; then gone=$(echo "$(ts) - $t0" | bc); say "drop gone from all machines at ${gone}s after delete ack"; fi
	[ -n "$gone" ] && [ $i -ge 3 ] && break
	sleep 1
done
[ -z "$gone" ] && say "FAIL drop still present after 70s"
sleep 5
snap after-delete | tee "$OUT/after-delete.txt"
nca_on m1 volumes list > "$OUT/vol-after-delete.json"
say "volumes after delete: $(python3 -c 'import json,sys;print([(i["app"],i["name"]) for i in json.load(open(sys.argv[1]))["items"]])' "$OUT/vol-after-delete.json" 2>&1)"
say "recreate app"
apply "$OUT/bp.json"
wait_n 120 r90 w 3 || say "WARN: not 3 containers after recreate"
sleep 8
snap after-recreate | tee "$OUT/after-recreate.txt"
for m in m1 m2 m3; do echo "$m: seen at start: $(docker exec $(ctr $m) docker exec $(docker exec $(ctr $m) docker ps -q --filter label=nca.alloc | head -1) cat /tmp/seen)"; done | tee -a "$OUT/after-recreate.txt"
for m in m1 m2 m3; do echo "$m: drop files: $(mx $m sh -c "ls $VOL/r90/drop | tr '\n' ' '")" ; done | tee -a "$OUT/after-recreate.txt"
