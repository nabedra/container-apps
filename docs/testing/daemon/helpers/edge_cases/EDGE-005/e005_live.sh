#!/usr/bin/env bash
# EDGE-005 live gap check (tester, 2026-12-07 final gap round): a one-machine cluster (machine ${B:-m5}, LIVE_PREFIX
# containers) with one RUNNING instance; leave and leave --force through the Unix socket (CLI) and through HTTPS (remote
# endpoint), plus DELETE with and without ?force=true: all `conflict`; machine record, voter list, container id and event
# count equal before and after; a write right after succeeds. Needs .agent/common.sh of the clone (lib.sh, mx, nca_on).
source "$HOME/wt/bbt-gap-live/.agent/common.sh"
B=${B:-m5}; BIP=$(ip_of $B)
O=$OUT/e005; mkdir -p $O
{
nca_on $B init --name gapB --advertise $BIP:7400 | head -c 200; echo
for i in $(seq 1 40); do mx $B test -S /run/nca/nca.sock && mx $B nca --json cluster status >/dev/null 2>&1 && break; sleep 2; done
mx $B sh -c 'cat > /tmp/solo.json' <<'J'
{"apps":[{"name":"solo","pods":[{"name":"p","image":"busybox:stable","replicas":1,"command":["sh","-c","trap 'exit 0' TERM; while true; do sleep 1; done"]}]}]}
J
nca_on $B blueprint apply /tmp/solo.json | tr '\n' ' '; echo
for i in $(seq 1 60); do [ "$(mx $B docker ps -q --filter label=nca.alloc | wc -l)" -ge 1 ] && break; sleep 3; done
sleep 5
mx $B cat /var/lib/nca/tls/ca.pem > $OUT/caB.pem
export NCA_TOKEN=$(mx $B nca --json token create --scope admin --ttl 3h </dev/null | TK) NCA_CA=$OUT/caB.pem
ID=$(mx $B nca --json machines list | J "d['items'][0]['id']")
echo "B machine id $ID, instance state: $(mx $B nca --json pods list | head -c 300 | tr '\n' ' ')"
api() { python3 $REPO/docs/testing/daemon/helpers/edge_cases/ADMISSION/api.py "$@" --host $BIP; }
snap() { echo "machine: $(mx $B nca --json machines get $ID | J "(d['id'],d.get('state'),d.get('status'),d.get('voter'))")"
 echo "voters: $(mx $B nca --json cluster status | J "d['voters']")"
 echo "containers: $(mx $B docker ps -q --filter label=nca.alloc | sort | tr '\n' ,)"
 echo "events machine.left: $(M=$B sock GET '/v1/events?cursor=0&limit=10000&types=machine.left' | grep -o 'machine.left' | wc -l) total events: $(M=$B sock GET '/v1/events?cursor=0&limit=10000' | grep -o '"seq"' | wc -l)"; }
snap > $O/before.txt; cat $O/before.txt
for f in "" "--force"; do
  out=$(mx $B nca --json machine leave $ID $f 2>&1); rc=$?
  echo "--- socket CLI leave $f rc=$rc :: $(echo $out | head -c 260)"
done
for f in false true; do
  echo "--- https POST :leave force=$f :: $(api POST "/v1/machines/$ID:leave" "{\"force\":$f}" | head -3 | tr '\n' ' ' | head -c 260)"
done
for q in "" "?force=true"; do echo "--- https DELETE $q :: $(api DELETE "/v1/machines/$ID$q" | head -3 | tr '\n' ' ' | head -c 260)"; done
for f in "" "?force=true"; do echo "--- socket DELETE $f :: $(M=$B sock DELETE "/v1/machines/$ID$f" | tr '\n' ' ' | head -c 260)"; done
sleep 3
snap > $O/after.txt
diff $O/before.txt $O/after.txt && echo "STATE IDENTICAL before/after"
echo "write after: $(printf 'v' | mx $B nca --json secret set after-refusal 2>&1 | tr '\n' ' ' | head -c 160)"
echo "secret list: $(mx $B nca --json secret list | tr '\n' ' ' | head -c 200)"
} > $O/e005.out 2>&1
