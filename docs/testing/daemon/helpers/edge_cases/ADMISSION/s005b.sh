source "$HOME/wt/bbt-adm-scripts/live_common.sh"
O=$OUT/mem
J() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
mx m3 cat /var/lib/nca/tls/ca.pem > $OUT/caB.pem
export NCA_TOKEN=$(mx m3 nca --json token create --scope admin --ttl 2h | J "d['token']") NCA_CA=$OUT/caB.pem
ID=$(mx m3 nca --json machines list | J "d['items'][0]['id']")
{
echo "B machine id $ID"
mx m3 sh -c 'cat > /tmp/solo.json' <<'J'
{"apps":[{"name":"solo","pods":[{"name":"p","image":"busybox:stable","replicas":1,"command":["sh","-c","trap 'exit 0' TERM; while true; do sleep 1; done"]}]}]}
J
nca_on m3 blueprint apply /tmp/solo.json >/dev/null 2>&1
for i in $(seq 1 30); do [ "$(mx m3 docker ps -q --filter label=nca.alloc | wc -l)" -ge 1 ] && break; sleep 4; done
sleep 5
snap() { echo "machine: $(mx m3 nca --json machines get $ID | J "(d['id'],d.get('state'),d.get('status'),d.get('voter'))")"
 echo "voters: $(mx m3 nca --json cluster status | J "d['voters']")"
 echo "containers: $(mx m3 docker ps -q --filter label=nca.alloc | sort | tr '\n' ,)"
 echo "events machine.left: $(M=m3 sock GET '/v1/events?cursor=0&types=machine.left' | grep -o 'machine.left' | wc -l) total events: $(M=m3 sock GET '/v1/events?cursor=0' | grep -o '"seq"' | wc -l)"; }
snap > $O/before5b.txt; cat $O/before5b.txt
for via in socket https; do for f in "" "--force"; do
  if [ $via = socket ]; then out=$(mx m3 nca --json machine leave $ID $f 2>&1); rc=$?
  else out=$(python3 ~/wt/bbt-adm-scripts/api.py POST "/v1/machines/$ID:leave" "{\"force\":$([ -n "$f" ] && echo true || echo false)}" --host 172.31.243.13 2>&1 | head -3); rc=https; fi
  echo "--- $via leave $f rc=$rc :: $(echo $out | head -c 300)"
done; done
for q in "" "?force=true"; do echo "--- https DELETE $q :: $(python3 ~/wt/bbt-adm-scripts/api.py DELETE "/v1/machines/$ID$q" --host 172.31.243.13 2>&1 | head -3 | tr '\n' ' ' | head -c 300)"; done
snap > $O/after5b.txt; diff $O/before5b.txt $O/after5b.txt && echo "STATE IDENTICAL"
echo "write after: $(printf 'v' | mx m3 nca --json secret set after-refusal 2>&1 | tr '\n' ' ' | head -c 120)"
} > $O/mem5b.out 2>&1
