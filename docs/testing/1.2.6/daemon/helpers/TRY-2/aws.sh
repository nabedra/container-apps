#!/usr/bin/env bash
# A trial for the builder of 1.2.6, not a record: a cluster of 1.2.5 that updates itself and moves from Caddy
# under load. m2's daemon is killed in the middle of the move, m4 has a certificate that can't be handed over,
# and then a 1.2.7 comes whose ingress does not start.
# minutes: 55
# timed: yes
# judged: no
# build: a 5deee38c9
# build: c docs/testing/1.2.6/daemon/helpers/TRY-2/next.patch
# build: d docs/testing/1.2.6/daemon/helpers/TRY-2/good.patch
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd); mkdir -p "$RECORD_OUT"; export HERE_ROOT=$PWD
export FIX_PREFIX=nca-128c FIX_SUBNET=172.31.221
F=$PWD/docs/testing/1.2.4/daemon/helpers/shared/final
W=$HOME/nca127/live-$FIX_PREFIX; UPD=$HOME/nca127/rel/updF
P=$FIX_SUBNET; EP="--endpoint https://$P.11:7400 --endpoint https://$P.12:7400 --endpoint https://$P.13:7400"
say() { printf '\n== %s %s\n' "$(date +%T.%3N)" "$*"; }
mx() { docker exec "$FIX_PREFIX-$1" sh -c "$2"; }
until_() { local end=$((SECONDS + $1)) what=$2; shift 2; until "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { say "NOT within time: $what"; return 1; }; sleep 0.2; done; say "$what"; }
# Three ingress machines, and pods that carry a load.
sed -i 's/\[ "m$i" != "$ingress" \] || flags/[[ " $ingress " != *" m$i "* ]] || flags/' "$F/cluster.sh"
sed -i 's/reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi"/reserved_cpu=0.5, reserved_memory="64Mi", max_memory="256Mi"/; s/routes=\[Route(domain, https=False)\]/routes=[Route(domain, https=False), Route("kept.test"), Route("odd.test"), Route("own.test", https="internal")] + ([Route("late.test", https=False)] if stamp != "1" or os.environ.get("LATE") else [])/' "$F/clients.py"
python3 -I - "$F/clients.py" <<'PY'
import sys
s = open(sys.argv[1]).read()
old = """'echo "ok $STAMP" > /tmp/index.html; """
assert s.count(old) == 1
slow = 'mkdir -p /tmp/cgi-bin; (echo "#!/bin/sh"; echo "sleep 75"; echo "echo Content-Type: text/plain"; echo echo; echo "echo slow") > /tmp/cgi-bin/slow; chmod +x /tmp/cgi-bin/slow; '
s = s.replace(old, "'" + slow + old[1:])
open(sys.argv[1], "w").write(s)
PY
# Nothing here may reach a real certificate authority.
sudo iptables -I DOCKER-USER -s $P.0/24 ! -d $P.0/24 -j DROP
{
tools=$(mktemp -d); curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
GO111MODULE=off CGO_ENABLED=0 "$tools/go/bin/go" build -o "$tools/toy" "$here/main.go" || exit 1
export HTTP_HOST=web.test HTTPS_HOST=kept.test
source "$F/aws.sh"
own_key "$NCA_BIN_a" "$UPD/A"; own_key "$NCA_BIN" "$UPD/B"; own_key "$NCA_BIN_c" "$UPD/C"; own_key "$NCA_BIN_d" "$UPD/D"
bash "$F/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
bash "$F/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
bash "$F/releases.sh" sign "$UPD/C" 1.2.7 "$UPD/release-C" --updates-from 1.2.6
bash "$F/releases.sh" sign "$UPD/D" 1.2.8 "$UPD/release-D" --updates-from 1.2.6
bash "$F/cluster.sh" up --manual --ingress "m2 m4" || exit 1

say "certificates that Caddy would have got from an authority"
c=$(mktemp -d); openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 90 -subj /CN=trial-ca -keyout $c/ca.key -out $c/ca.crt 2>/dev/null
for d in kept odd; do
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=$d.test -keyout $c/$d.p8 -out $c/$d.csr 2>/dev/null
    printf 'subjectAltName=DNS:%s.test\nextendedKeyUsage=serverAuth\n' $d >$c/ext
    openssl x509 -req -in $c/$d.csr -CA $c/ca.crt -CAkey $c/ca.key -CAcreateserial -days 89 -extfile $c/ext -out $c/$d.leaf 2>/dev/null
    cat $c/$d.leaf $c/ca.crt >$c/$d.crt; openssl ec -in $c/$d.p8 -out $c/$d.key 2>/dev/null
done
plant() { # MACHINE NAME
    local dir=/var/lib/nca/caddy/data/caddy/certificates/acme-v02.api.letsencrypt.org-directory/$2.test
    mx $1 "mkdir -p $dir"; for e in crt key; do docker exec -i "$FIX_PREFIX-$1" sh -c "cat >$dir/$2.test.$e; chmod 600 $dir/$2.test.$e" <$c/$2.$e; done
    printf '{"sans":["%s.test"],"issuer_data":{"url":"https://acme-v02.api.letsencrypt.org/acme/cert/1","ca":"https://acme-v02.api.letsencrypt.org/directory"}}' $2 | docker exec -i "$FIX_PREFIX-$1" sh -c "cat >$dir/$2.test.json"
}
for m in m1 m2 m4; do plant $m kept; done; plant m4 odd
# The cluster takes what Caddy kept only when a root it trusts signed it.
for m in m1 m2 m3 m4 m5; do docker exec -i "$FIX_PREFIX-$m" sh -c 'cat >/etc/nca/trial-ca.pem' <$c/ca.crt; mx $m 'sed -i "0,/{/s//{\"extra_acme_roots\":[\"\/etc\/nca\/trial-ca.pem\"],/" /etc/nca/config.json'; done
bash "$F/cluster.sh" py setup-app --app web --replicas 4
who() { for m in 1 2 4; do for d in kept own odd; do printf 'm%s %-5s ' $m $d; printf '%s ' "$(curl -sSk -m 5 -o /dev/null -w '%{http_code}' -D - --resolve $d.test:443:$P.1$m https://$d.test/ 2>&1 | grep -iE '^[0-9]|^server|^via|curl' | tr -d '\r' | tr '\n' ' ')"; echo | timeout 5 openssl s_client -connect $P.1$m:443 -servername $d.test 2>/dev/null | openssl x509 -noout -issuer -serial 2>/dev/null | tr '\n' ' '; echo; done; done; }
sleep 5; say "before"; who
mx m4 'echo broken >/var/lib/nca/caddy/data/caddy/certificates/acme-v02.api.letsencrypt.org-directory/odd.test/odd.test.key'
mx m2 'touch /var/lib/nca/ingress-pause-4 /var/lib/nca/ingress-pause-7 /var/lib/nca/ingress-pause-10'

for m in m1 m2; do mx $m 'sed -i "0,/{/s//{\"ingress_caddy_stay\":{\"secs\":150,\"nanos\":0},/" /etc/nca/config.json; head -c 120 /etc/nca/config.json; echo'; done
say "load, then the update"
"$tools/toy" load ${LOAD_SECONDS:-240} 100 24 $P.12 $P.12 >"$RECORD_OUT/load-m2.txt" 2>&1 & l2=$!
"$tools/toy" load ${LOAD_SECONDS:-240} 40 12 $P.11 $P.11 >"$RECORD_OUT/load-m1.txt" 2>&1 & l1=$!
"$tools/toy" load ${LOAD_SECONDS:-240} 40 12 $P.14 $P.14 >"$RECORD_OUT/load-m4.txt" 2>&1 & l4=$!
sleep 2
for n in 11 12; do (began=$(date +%s); curl -sS -m 200 -D - -H 'Host: web.test' http://$P.$n/cgi-bin/slow 2>&1 | tr -d '\r' | tr '\n' ' '; echo "after $(($(date +%s) - began)) s from $n") >"$RECORD_OUT/slow-$n.txt" & done
sleep 5; cat "$RECORD_OUT"/slow-*.txt
bash "$F/source.sh" publish "$UPD/release-B"; bash "$F/cluster.sh" py start
bash "$F/cluster.sh" py wait --version 1.2.6 $EP
say "all machines are 1.2.6"
held() { mx m2 "test -e /var/lib/nca/ingress-paused-$1"; }
serves() { mx m2 'test -S /run/nca/nca.sock && nca --json status'; }
for step in 4 7; do
    until_ 180 "m2 is paused after step $step" held $step || break
    sleep 2; mx m2 'cat /var/lib/nca/ingress.json; echo; systemctl list-units --all --no-legend --plain "nca-ingress*"'
    mx m2 "systemctl kill -s KILL nca; rm -f /var/lib/nca/ingress-pause-$step /var/lib/nca/ingress-paused-$step"
    say "killed at step $step"
done
until_ 120 "m2 is ours" mx m2 'grep -q "\"phase\":\"ours\"" /var/lib/nca/ingress.json'
moved() { bash "$F/cluster.sh" cli m1 machines | python3 -c 'import json,sys; [print(m["id"]) for m in json.load(sys.stdin)["items"]]' | while read -r id; do bash "$F/cluster.sh" cli m1 machine get "$id" | python3 -c 'import json,sys; m=json.load(sys.stdin); print(m["address"], m.get("ingress"), m.get("daemon_version"), "|", m.get("ingress_note"))'; done; }
files() { for m in 1 2 4; do printf 'm%s ' $m; mx m$m 'cat /var/lib/nca/ingress.json; echo; docker ps -a --format "   {{.Names}} {{.Status}}"; systemctl list-units --all --no-legend --plain "nca-ingress*" | sed "s/^/   /"'; done; }
until_ 120 "m4 is done one way or the other" mx m4 'grep -q note /var/lib/nca/ingress.json && ! grep -q "\"note\":null" /var/lib/nca/ingress.json'
until_ 120 "m1 is ours" mx m1 'grep -q "\"phase\":\"ours\"" /var/lib/nca/ingress.json'
sleep 10; say "after the move"; moved; files; who

say "a new route: Caddy's last connections end, and the daemon is killed at step 10"
cat >"$W/late.py" <<PY
PY
(LATE=1 docker run --rm --network $FIX_PREFIX-net -e LATE=1 -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 -e NCA_ENDPOINT=https://$P.11:7400 -e "NCA_FIXTURE_IMAGE=$P.${REG:-29}:5000/live/busybox:stable" -v "$PWD/sdk/python:/sdk:ro" -v "$F:/fix:ro" -v "$W/api_key:/key:ro" python:3.11-slim-bookworm python -u /fix/clients.py setup-app --app web --replicas 4) &
until_ 90 "m2 is paused at step 10" held 10 && { mx m2 'systemctl kill -s KILL nca; rm -f /var/lib/nca/ingress-pause-10 /var/lib/nca/ingress-paused-10'; say "killed at step 10"; }
sleep 5; files; sleep 45; cat "$RECORD_OUT"/slow-*.txt; files; for m in 1 2 4; do printf 'late.test m%s ' $m; curl -sS -m 5 -o /dev/null -w '%{http_code}\n' -H 'Host: late.test' http://$P.1$m/; done
wait $l1 $l2 $l4

say "m4 is repaired and its daemon started again"
"$tools/toy" load 40 40 12 $P.14 $P.14 >"$RECORD_OUT/load-retry-m4.txt" 2>&1 & l4=$!
docker exec -i "$FIX_PREFIX-m4" sh -c 'cat >/var/lib/nca/caddy/data/caddy/certificates/acme-v02.api.letsencrypt.org-directory/odd.test/odd.test.key' <$c/odd.key
sleep 3; mx m4 'cat /var/lib/nca/ingress.json; echo; systemctl restart nca'; say "restarted"
until_ 60 "m4 is ours" mx m4 'grep -q "\"phase\":\"ours\"" /var/lib/nca/ingress.json'
sleep 3; moved; who; wait $l4

say "Caddy is cleaned up after its time"
gone() { ! mx $1 'docker ps -a --format "{{.Names}}" | grep -q caddy'; }
until_ 60 "m1 has no Caddy" gone m1; until_ 60 "m2 has no Caddy" gone m2
for m in m1 m2; do mx $m 'cat /var/lib/nca/ingress.json; echo; docker images --format "{{.Repository}}:{{.Tag}}"; ls /var/lib/nca'; done

say "a 1.2.7 whose ingress does not start"
"$tools/toy" load 100 100 24 $P.12 $P.12 >"$RECORD_OUT/load-127-m2.txt" 2>&1 & l2=$!
"$tools/toy" load 100 100 24 $P.11 $P.11 >"$RECORD_OUT/load-127-m1.txt" 2>&1 & l1=$!
sleep 5; bash "$F/source.sh" publish "$UPD/release-C"; bash "$F/cluster.sh" py start
bash "$F/cluster.sh" py wait --version 1.2.7 --timeout 60 $EP
moved; files; mx m1 'nca --version'
wait $l1 $l2; who

say "a 1.2.8 that is good"
"$tools/toy" load 90 200 48 $P.12 $P.12 >"$RECORD_OUT/load-128-m2.txt" 2>&1 & l2=$!
"$tools/toy" load 90 200 48 $P.11 $P.11 >"$RECORD_OUT/load-128-m1.txt" 2>&1 & l1=$!
sleep 5; bash "$F/source.sh" publish "$UPD/release-D"; bash "$F/cluster.sh" py start
bash "$F/cluster.sh" py wait --version 1.2.8 --timeout 80 $EP
sleep 2; moved; files; for m in 1 2; do mx m$m 'ls /run/nca-ingress; ps -eo pid,etimes,args | grep "[i]ngress --number"'; done
wait $l1 $l2; who

say "m5 becomes an ingress machine while another program has port 80, and stops being one"
mx m5 '(openssl s_server -accept 80 -nocert -cipher aNULL >/dev/null 2>&1 </dev/zero &)'; sleep 1; mx m5 'ss -Hltnp "( sport = :80 )"'
id5=0000000000000005; one() { bash "$F/cluster.sh" cli m1 machine get $id5 | python3 -c 'import json,sys; m=json.load(sys.stdin); print(m["ingress"], m["labels"], "|", m.get("ingress_note"))'; }
ask5() { printf 'http '; curl -sS -m 5 -o /dev/null -w '%{http_code}\n' -H 'Host: web.test' http://$P.15/ 2>&1; printf 'https '; curl -sSk -m 5 -o /dev/null -w '%{http_code}\n' --resolve kept.test:443:$P.15 https://kept.test/ 2>&1; }
bash "$F/cluster.sh" cli m1 machine label $id5 ingress=true | head -c 300; echo; sleep 12; one; ask5
mx m5 'pkill openssl'; say "the other program is gone"; sleep 20; one; ask5
bash "$F/cluster.sh" cli m1 machine label $id5 ingress- | head -c 300; echo; sleep 10; one; ask5
mx m5 'cat /var/lib/nca/ingress.json 2>&1; systemctl list-units --all --no-legend --plain "nca-ingress*"; ss -Hltnp "( sport = :80 or sport = :443 )"; ls /run/nca-ingress'
say "m1 is started anew"
docker restart -t 30 "$FIX_PREFIX-m1" >/dev/null; say "it is up"
until_ 120 "m1 answers" curl -sSf -m 1 -H 'Host: web.test' http://$P.11/
until_ 120 "m1 answers with a certificate" curl -sSkf -m 2 --resolve kept.test:443:$P.11 https://kept.test/
sleep 5; files; who
} 2>&1 | tee "$RECORD_OUT/try.txt"
for m in 1 2 3 4 5; do mx m$m 'journalctl -o short-precise --no-pager -u "nca*"' >"$RECORD_OUT/m$m.journal.txt" 2>&1; done
for m in 1 2 4; do mx m$m 'for c in $(docker ps -aq --filter name=caddy); do docker logs $c 2>&1 | tail -100; done' >"$RECORD_OUT/m$m.caddy.txt" 2>&1; done
grep -c FAILED "$RECORD_OUT"/load-*.txt; grep -h FAILED "$RECORD_OUT"/load-*.txt | head -20
bash "$F/cluster.sh" down
exit 0
