#!/usr/bin/env bash
# RES-018: retained volumes stay listed until deleted (live). Usage: res018.sh [outdir-suffix]
export LIVE_PREFIX=bbt-del LIVE_SUBNET_PREFIX=172.31.247
source "$(dirname "$0")/lib.sh"
OUT=$OUT/res018${1:-}; mkdir -p "$OUT"; LOG=$OUT/driver.log
bp() { cat <<EOF
{"apps":[{"name":"$1","volumes":[{"name":"data","type":"persistent","scope":"pod","retain":true,"size":"10Mi"}],
 "pods":[{"name":"w","image":"busybox:stable","replicas":1,"mounts":[{"volume":"data","path":"/data"}],
 "command":["sh","-c","trap 'exit 0' TERM; [ -e /data/f ] || dd if=/dev/urandom of=/data/f bs=1k count=1024 2>/dev/null; while true; do sleep 1; done"],"grace_period":"2s"}]}]}
EOF
}
load
for a in r18a r18b; do bp $a > $OUT/$a.json; apply $OUT/$a.json; done
wait_n 90 r18a w 1; wait_n 90 r18b w 1; sleep 5
HA=$(machine_of r18a w 0); HB=$(machine_of r18b w 0)
say "homes: r18a on $HA, r18b on $HB"
FA=$VOL/r18a/data/w/0/f; FB=$VOL/r18b/data/w/0/f
SHA_A=$(mx $HA sha256sum $FA | cut -c1-16); SHA_B=$(mx $HB sha256sum $FB | cut -c1-16)
say "sizes: $(mx $HA stat -c %s $FA) $(mx $HB stat -c %s $FB); sha A=$SHA_A B=$SHA_B"
LEADER=$(nca_on m1 cluster status | python3 -c 'import json,sys;print(json.load(sys.stdin)["leader"])')
LM=$(for m in m1 m2 m3; do id=$(nca_on $m machines list | python3 -c 'import json,sys;[print(i["id"]) for i in json.load(sys.stdin)["items"] if i["info"]["hostname"]=="'$m'"]' 2>/dev/null | head -1); done; true)
# machine id -> hostname map from m1
LM=$(nca_on m1 machines list | python3 -c 'import json,sys
for i in json.load(sys.stdin)["items"]:
    if i["id"]=="'$LEADER'": print(i["info"]["hostname"])')
say "leader=$LEADER machine=$LM"
for m in m1 m2 m3; do [ "$m" != "$LM" ] && [ "$m" != "$HA" ] && READER=$m && break; done
[ -z "${READER:-}" ] && for m in m1 m2 m3; do [ "$m" != "$LM" ] && READER=$m && break; done
say "reader=$READER"
say "list before delete: $(nca_on $READER volumes list | python3 -c 'import json,sys;print([(i["app"],i["name"],i["homes"]) for i in json.load(sys.stdin)["items"] if i["app"].startswith("r18")])')"
nca_on $READER app delete r18a >>"$LOG"; nca_on $READER app delete r18b >>"$LOG"
T0=$(ts); say "both apps deleted"
done_kill=0; done_restart=0; done_leader_back=0; bad=0; polls=0
while :; do
	el=$(echo "$(ts)-$T0" | bc); [ "$(echo "$el > 125" | bc)" = 1 ] && break
	if [ $done_kill = 0 ] && [ "$(echo "$el >= 10" | bc)" = 1 ]; then say "ACTION stop leader daemon on $LM"; mx $LM systemctl stop nca; done_kill=1; fi
	if [ $done_restart = 0 ] && [ "$(echo "$el >= 30" | bc)" = 1 ]; then say "ACTION restart daemon on home $HA"; mx $HA systemctl restart nca; done_restart=1; fi
	if [ $done_leader_back = 0 ] && [ "$(echo "$el >= 80" | bc)" = 1 ]; then say "ACTION start leader daemon $LM"; mx $LM systemctl start nca; done_leader_back=1; fi
	out=$(timeout 20 docker exec -i $(ctr $READER) nca --json volumes list 2>&1)
	row=$(echo "$out" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin); v={(i["app"],i["name"]):[h["machine"] for h in i.get("homes",[])] for i in d["items"]}
    print("A=%s B=%s" % (v.get(("r18a","data"),"MISSING"), v.get(("r18b","data"),"MISSING")))
except Exception as e: print("LISTERR", str(e)[:60])')
	fa=$(mx $HA test -f $FA && echo file-ok || echo FILE-MISSING); fb=$(mx $HB test -f $FB && echo file-ok || echo FILE-MISSING)
	say "t=${el%.*}s list: $row | $fa $fb"
	polls=$((polls+1)); echo "$row$fa$fb" | grep -q "MISSING\|LISTERR" && bad=$((bad+1))
	sleep 5
done
say "polls=$polls bad_polls=$bad"
say "sha after: A=$(mx $HA sha256sum $FA | cut -c1-16) B=$(mx $HB sha256sum $FB | cut -c1-16)"
nca_on $READER volumes list > $OUT/list-before-delete.json
say "-- explicit delete of r18a/data"
t0=$(ts); nca_on $READER volumes delete r18a/data >>"$LOG"; say "delete returned after $(echo "$(ts)-$t0"|bc)s"
lg=""; dg=""
for i in $(seq 1 70); do
	[ -z "$lg" ] && ! nca_on $READER volumes list | grep -q '"r18a"' && lg=$(echo "$(ts)-$t0"|bc)
	[ -z "$dg" ] && ! mx $HA test -e $VOL/r18a/data && dg=$(echo "$(ts)-$t0"|bc)
	[ -n "$lg" ] && [ -n "$dg" ] && break; sleep 1
done
say "r18a unlisted after ${lg:-NEVER}s; data dir gone after ${dg:-NEVER}s"
say "r18b still listed: $(nca_on $READER volumes list | python3 -c 'import json,sys;print([(i["app"],i["name"]) for i in json.load(sys.stdin)["items"] if i["app"].startswith("r18")])'); file: $(mx $HB test -f $FB && echo ok || echo MISSING)"
nca_on $READER volumes list > $OUT/list-after-delete.json
