#!/usr/bin/env bash
# EDGE-003 live gap check (tester, 2026-12-07 final gap round). Fixture (LIVE_PREFIX containers): cluster A on m1 m2 m3
# (3 voters, workloads running), cluster B = m5 (1 machine, workload), and m4 holding RESTORED state (`nca init --restore`
# of a backup of A). Attempts: `nca init` on a voter, a member, B's machine and the restored machine (with --pod-cidr and
# --restore flags too); `nca join` with a fresh token of the machine's own cluster and with a token of another cluster.
# SHA-256 of /etc/nca/config.json and every file under /var/lib/nca/tls on every machine, cluster ids, machine ids, every
# token's uses_left, event counts, revisions and running container ids are compared before and after.
# Then the negative control: NCA_NEG=1 installs a build without the already-initialised check on m5 (a separate discarded
# build) and repeats `nca init` there.
source "$HOME/wt/bbt-gap-live/.agent/common.sh"
O=$OUT/e003; mkdir -p $O
A=(m1 m2 m3); ALL=(m1 m2 m3 m4 m5)
if [ -z "$NCA_NEG" ]; then
{
# restored machine R = m4
mx m1 nca --json cluster backup /var/lib/nca/gapA.backup | head -c 200; echo
docker cp $(ctr m1):/var/lib/nca/gapA.backup $O/a.backup && docker cp $O/a.backup $(ctr m4):/var/lib/nca/gapA.backup
nca_on m4 init --name gapR --advertise $(ip_of m4):7400 --restore /var/lib/nca/gapA.backup | head -c 300; echo
for i in $(seq 1 60); do mx m4 nca --json cluster status >/dev/null 2>&1 && break; sleep 2; done
ATOK=$(nca_on m1 token create --scope join --ttl 3h --max-uses 9 | TK)
BTOK=$(nca_on m5 token create --scope join --ttl 3h --max-uses 9 | TK)
RTOK=$(nca_on m4 token create --scope join --ttl 3h --max-uses 9 | TK)
echo "workloads: m1=$(mx m1 docker ps -q --filter label=nca.alloc | wc -l) m2=$(mx m2 docker ps -q --filter label=nca.alloc | wc -l) m3=$(mx m3 docker ps -q --filter label=nca.alloc | wc -l) m4=$(mx m4 docker ps -q --filter label=nca.alloc | wc -l) m5=$(mx m5 docker ps -q --filter label=nca.alloc | wc -l)"
sleep 20
snap() {
 for m in "${ALL[@]}"; do
  echo "[$m] files: $(mx $m sh -c 'sha256sum /etc/nca/config.json; find /var/lib/nca/tls -type f | sort | xargs -r sha256sum' | sha256sum | cut -c1-16) $(mx $m sh -c 'sha256sum /etc/nca/config.json /var/lib/nca/tls/*' | awk '{print $1}' | cut -c1-8 | tr '\n' ' ')"
  echo "[$m] cluster: $(mx $m nca --json cluster status | J "(d['id'],d['name'],d['revision'],d['voters'])")"
  echo "[$m] machines: $(mx $m nca --json machines list | J "sorted(i['id'] for i in d['items'])")"
  echo "[$m] tokens: $(mx $m nca --json token list | J "sorted((t['id'],t.get('uses_left')) for t in d['items'] if t.get('scope')=='join')")"
  echo "[$m] events: $(M=$m sock GET '/v1/events?cursor=0&limit=10000' | grep -o '"seq"' | wc -l)"
  echo "[$m] containers: $(mx $m docker ps -q | sort | tr '\n' ,)"
 done; }
snap > $O/before.txt; cat $O/before.txt
tryit() { # machine label cmd... ; token from env TOKV
  local m=$1 label=$2; shift 2
  if [ -n "$TOKV" ]; then out=$(printf '%s' "$TOKV" | mx $m nca --json "$@" 2>&1); else out=$(mx $m nca --json "$@" 2>&1); fi; rc=$?
  echo "--- [$m] $label rc=$rc :: $(echo $out | head -c 330)"; }
IP() { ip_of $1; }
TOKV= tryit m1 "init (voter of A)" init --name other --advertise $(IP m1):7400
TOKV= tryit m1 "init --pod-cidr (voter of A)" init --name other --advertise $(IP m1):7400 --pod-cidr 10.200.0.0/16
TOKV=$BTOK tryit m1 "join B token --ingress (voter of A)" join --token-stdin --peer $(IP m5):7400 --advertise $(IP m1):7400 --ingress
TOKV=$ATOK tryit m1 "join fresh A token (voter of A)" join --token-stdin --peer $(IP m1):7400 --advertise $(IP m1):7400
TOKV= tryit m2 "init (member of A)" init --name other --advertise $(IP m2):7400
TOKV=$ATOK tryit m2 "join fresh A token (own cluster)" join --token-stdin --peer $(IP m1):7400 --advertise $(IP m2):7400
TOKV=$BTOK tryit m2 "join B token" join --token-stdin --peer $(IP m5):7400 --advertise $(IP m2):7400
TOKV=$BTOK tryit m3 "join B token" join --token-stdin --peer $(IP m5):7400 --advertise $(IP m3):7400
TOKV= tryit m5 "init (machine of B)" init --name again --advertise $(IP m5):7400
TOKV=$ATOK tryit m5 "join A token (machine of B)" join --token-stdin --peer $(IP m1):7400 --advertise $(IP m5):7400
TOKV=$BTOK tryit m5 "join fresh B token (own cluster)" join --token-stdin --peer $(IP m5):7400 --advertise $(IP m5):7400
TOKV= tryit m4 "init (restored machine)" init --name again --advertise $(IP m4):7400
TOKV= tryit m4 "init --restore (restored machine)" init --name again --advertise $(IP m4):7400 --restore /var/lib/nca/gapA.backup
TOKV=$RTOK tryit m4 "join fresh token of its own (restored) cluster" join --token-stdin --peer $(IP m4):7400 --advertise $(IP m4):7400
TOKV=$ATOK tryit m4 "join A token" join --token-stdin --peer $(IP m1):7400 --advertise $(IP m4):7400
TOKV=$BTOK tryit m4 "join B token" join --token-stdin --peer $(IP m5):7400 --advertise $(IP m4):7400
sleep 10
snap > $O/after.txt
echo "=== diff before/after"; diff $O/before.txt $O/after.txt && echo "STATE IDENTICAL before/after (all 5 machines)"
} > $O/e003.out 2>&1
else
# negative control on m5 (cluster B): a build without the already-initialised check
{
BID_BEFORE=$(mx m5 nca --json cluster status | J "d['id']"); echo "B id before: $BID_BEFORE"
echo "files before: $(mx m5 sh -c 'sha256sum /etc/nca/config.json /var/lib/nca/tls/*' | awk '{print $1}' | cut -c1-8 | tr '\n' ' ')"
docker cp $REPO/.agent/nca-neg $(ctr m5):/usr/local/bin/nca-neg
mx m5 sh -c 'chmod +x /usr/local/bin/nca-neg && mv -f /usr/local/bin/nca-neg /usr/local/bin/nca && touch /etc/nca/neg-no-init-check && systemctl restart nca'
for i in $(seq 1 30); do mx m5 test -S /run/nca/nca.sock && break; sleep 2; done; sleep 5
out=$(mx m5 nca --json init --name other --advertise $(ip_of m5):7400 2>&1); echo "neg init rc=$? :: $(echo $out | head -c 300)"
sleep 8
echo "B id after: $(mx m5 nca --json cluster status 2>&1 | J "d['id']" 2>&1 | head -c 200)"
echo "files after: $(mx m5 sh -c 'sha256sum /etc/nca/config.json /var/lib/nca/tls/*' | awk '{print $1}' | cut -c1-8 | tr '\n' ' ')"
} > $O/e003-neg.out 2>&1
fi
