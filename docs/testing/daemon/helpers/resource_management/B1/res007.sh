#!/usr/bin/env bash
# RES-007: app delete leaves no network or volume orphans (live, 3 machines).
export LIVE_PREFIX=bbt-del LIVE_SUBNET_PREFIX=172.31.247
source "$(dirname "$0")/lib.sh"
OUT=$OUT/res007${1:-}; mkdir -p "$OUT"; LOG=$OUT/driver.log
cat > $OUT/peer.json <<EOF
{"apps":[{"name":"peer","pods":[{"name":"srv","image":"busybox:stable","replicas":1,"ports":[8080],"command":["sh","-c","exec httpd -f -p 8080 -h /tmp"]}]}]}
EOF
cat > $OUT/r7.json <<EOF
{"apps":[{"name":"peer","pods":[{"name":"srv","image":"busybox:stable","replicas":1,"ports":[8080],"command":["sh","-c","exec httpd -f -p 8080 -h /tmp"]}]},
{"name":"r7","placement":{"strategy":"spread"},
 "volumes":[{"name":"d","type":"persistent","scope":"pod","retain":false}],
 "pods":[{"name":"a","image":"nginx:stable-alpine","replicas":2,"ports":[80],"lifecycle":{"grace_period":"5s"},"mounts":[{"volume":"d","path":"/data"}],
   "readiness":{"type":"http","path":"/","port":80,"interval":"2s","timeout":"1s","retries":2}},
  {"name":"b","image":"busybox:stable","replicas":2,"lifecycle":{"grace_period":"5s"},"command":["sh","-c","trap 'exit 0' TERM; echo x > /tmp/x; while true; do sleep 1; done"]}],
 "routes":[{"name":"web","domain":"r7.live.test","target":"a:80","https":false}]}],
 "connections":[{"source":"r7","target":"peer/srv","ports":[8080],"protocol":"tcp"}]}
EOF
load; docker exec bbt-del-m1 nca --json app delete r7 >/dev/null 2>&1; sleep 1
apply $OUT/r7.json; wait_n 120 r7 a 2; wait_n 60 r7 b 2; wait_n 60 peer srv 1; sleep 12
IPS=""; for pp in "r7 a" "r7 b"; do for m in m1 m2 m3; do machine_running $m || continue
	for id in $(mx $m docker ps -q --filter label=nca.alloc); do
		l=$(mx $m docker inspect -f '{{index .Config.Labels "nca.alloc"}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $id); echo "$m $l"; done; done; done | sort -u | tee $OUT/containers.txt
PODIPS=$(awk '$2 ~ /^r7\// {print $3}' $OUT/containers.txt | sort -u | tr '\n' ' ')
[ -z "$PODIPS" ] && { say "FIXTURE FAILURE: no r7 pods"; exit 2; }
say "r7 pod IPs: $PODIPS"
HOSTS=$(awk '$2 ~ /^r7\// {print $1}' $OUT/containers.txt | sort -u | tr '\n' ' '); say "machines hosting r7: $HOSTS; peer on: $(awk '$2 ~ /^peer\// {print $1}' $OUT/containers.txt)"
gw() { mx $1 ip -4 -o addr show dev nca0 | awk '{print $4}' | cut -d/ -f1; }
probe() { # one line per machine, run in parallel: dns route-config nft overlay(route+fdb) neigh volume, with a timestamp
	local m ipre; ipre=$(echo $PODIPS | tr ' ' '|' | sed 's/\./\\./g')
	for m in m1 m2 m3; do (
		g=$(gw $m)
		dns=$(mx $m docker run --rm --network host busybox:stable sh -c "for n in a-0 a-1 b-0 b-1 a b; do nslookup \$n.r7.internal $g 2>/dev/null | awk '/^Address/ && !/:53/' | grep -q . && echo hit; done | wc -l" 2>/dev/null)
		pc=$(mx $m sh -c 'curl -s 127.0.0.1:2019/config/ 2>/dev/null' | grep -c 'r7.live.test')
		nf=$(mx $m sh -c 'nft list ruleset 2>/dev/null' | grep -Ec "$ipre|r7")
		ov=$( (mx $m sh -c 'ip route; bridge fdb show 2>/dev/null'; true) | grep -Ec "$ipre")
		ne=$( (mx $m sh -c 'ip neigh'; true) | grep -Ec "$ipre")
		vo=$(mx $m sh -c "ls $VOL/r7 2>/dev/null | wc -l")
		echo "$m dns=$dns proxycfg=$pc nft=$nf overlay=$ov neigh=$ne vol=$vo"
	) > $OUT/.p.$m & done; wait; cat $OUT/.p.m1 $OUT/.p.m2 $OUT/.p.m3
}
route() { for m in m1 m2 m3; do curl -s -o /dev/null -m 2 -w '%{http_code}' -H 'Host: r7.live.test' http://$(ip_of $m)/ 2>/dev/null; echo -n " "; done; }
say "BEFORE: route codes $(route)"; probe | tee $OUT/snapshot-before.txt
[ -n "${MUT:-}" ] && for m in m1 m2 m3; do mx $m touch /etc/$MUT; done
say "delete app r7"; T0=$(ts); nca_on m1 app delete r7 >>"$LOG"; say "ack after $(echo "$(ts)-$T0"|bc)s"; T0=$(ts)
: > $OUT/poll.log
while [ "$(echo "$(ts)-$T0 < 75"|bc)" = 1 ]; do
	r=$(route); { echo "t=$(echo "$(ts)-$T0"|bc|cut -c1-6) route=$r"; probe; } >> $OUT/poll.log
done
awk '/^t=/{t=$1} /dns=/{print t, $0}' $OUT/poll.log | awk '{print}' > $OUT/poll-flat.txt
say "first poll where all machines show dns=0: $(awk '/dns=/{split($0,a," "); t=$1; if ($3!="dns=0") bad[t]=1} END{}' $OUT/poll.log)"
python3 - $OUT/poll.log <<'PY' | tee -a $OUT/trace.log
import sys,re
polls=[];cur=None
for l in open(sys.argv[1]):
    l=l.strip()
    if l.startswith('t='): cur={'t':float(l.split()[0][2:]),'route':l.split('route=')[1],'m':[]};polls.append(cur)
    elif cur is not None: cur['m'].append(dict(kv.split('=') for kv in l.split()[1:]))
def first(pred):
    for i,p in enumerate(polls):
        if all(pred(p,j) for j in range(i,len(polls))): return p['t']
print('route not 200 (stable) from:',first(lambda p,_: '200' not in p['route'] ) if False else first(lambda p,_: '200' not in p['route']))
for k in ('dns','proxycfg','nft','overlay','neigh','vol'):
    print(k,'all zero (stable) from t=',first(lambda p,_,k=k: all(x[k]=='0' for x in p['m'])))
print('last poll:',polls[-1])
PY
