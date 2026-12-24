#!/usr/bin/env bash
# A trial for the builder of 1.2.6, not a record: what the review of the move from Caddy found, on a cluster of
# 1.2.5 that moves: a port of another program, a file that can't be written, a crash loop, a hang, a lost role,
# a machine that leaves, and images that someone else needs.
# minutes: 50
# timed: yes
# judged: no
# build: a 5deee38c9
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd); mkdir -p "$RECORD_OUT"
export FIX_PREFIX=nca-128c FIX_SUBNET=172.31.221
F=$PWD/docs/testing/1.2.4/daemon/helpers/shared/final
W=$HOME/nca127/live-$FIX_PREFIX; UPD=$HOME/nca127/rel/updF
P=$FIX_SUBNET; EP="--endpoint https://$P.11:7400 --endpoint https://$P.12:7400 --endpoint https://$P.13:7400"
REG=$P.29:5000
say() { printf '\n== %s %s\n' "$(date +%T.%3N)" "$*"; }
mx() { docker exec "$FIX_PREFIX-$1" sh -c "$2"; }
cli() { bash "$F/cluster.sh" cli "$@"; }
until_() { local end=$((SECONDS + $1)) what=$2; shift 2; until "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { say "NOT within time: $what"; return 1; }; sleep 0.2; done; say "$what"; }
sed -i 's/\[ "m$i" != "$ingress" \] || flags/[[ " $ingress " != *" m$i "* ]] || flags/' "$F/cluster.sh"
sudo iptables -I DOCKER-USER -s $P.0/24 ! -d $P.0/24 -j DROP
phase() { mx $1 "grep -q '\"phase\":\"$2\"' /var/lib/nca/ingress.json"; }
answers() { curl -sSf -m 1 -o /dev/null -H 'Host: web.test' http://$P.1$1/; }
note() { cli m1 machine get 000000000000000$1 | python3 -c 'import json,sys; m=json.load(sys.stdin); print(m["address"], m.get("daemon_version"), m["labels"], "|", m.get("ingress_note"))'; }
state() { for m in "$@"; do printf 'm%s ' $m; mx m$m 'cat /var/lib/nca/ingress.json 2>&1; echo; docker ps -a --format "   {{.Names}} {{.Status}}"; systemctl list-units --all --no-legend --plain "nca-ingress@*" "nca-ingress-*.socket" | sed "s/^/   /"'; note $m; done; }
moves() { mx $1 'journalctl -u nca -o cat --no-pager | grep -c "moving from Caddy to"'; }
probe() { # MACHINE SECONDS FILE: a new connection every 100 ms, each with 1 s
    local end=$(($(date +%s) + $2)); while [ "$(date +%s)" -lt $end ]; do
        (at=$(date +%T.%3N); curl -sS -m 1 -o /dev/null -w '%{http_code}' -H 'Host: web.test' http://$P.1$1/ 2>/dev/null | sed "s/^/$at /; s/\$/\n/") >>"$3" & sleep 0.1
    done; wait; }
outage() { sort "$1" | awk '$2 != 200 {n++; if (!f) f=$1; l=$1} END {print NR, "requests,", n+0, "not answered with 200, the first at", f, "the last at", l}'; }
sdk() { docker run --rm --network $FIX_PREFIX-net -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD/sdk/python:/sdk:ro" -v "$W/api_key:/key:ro" python:3.11-slim-bookworm python -c "
from nabedra_container_apps import *
web = App('web', image='$REG/live/busybox:stable', port=8080, scale=4, command=['sh', '-c', 'echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp'], routes=[Route('web.test', https=False)], stop_timeout='1s')
idle = App('idle', image='$REG/live/caddy:2.11.3', port=80, scale=0)
with Cluster('https://$P.11:7400', api_key=open('/key').read().strip(), timeout='30s') as c:
    $1"; }
{
tools=$(mktemp -d); curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
GO111MODULE=off CGO_ENABLED=0 "$tools/go/bin/go" build -o "$tools/toy" "$here/../TRY-2/main.go" || exit 1
export HTTP_HOST=web.test HTTPS_HOST=web.test
source "$F/aws.sh"
own_key "$NCA_BIN_a" "$UPD/A"; own_key "$NCA_BIN" "$UPD/B"
bash "$F/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
bash "$F/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
bash "$F/cluster.sh" up --manual --ingress "m2 m4" || exit 1
ref=$(cat "$W/registry-push-ref"); ref=${ref%/live/*}/live/caddy:2.11.3
docker tag caddy:2.11.3 "$ref" && docker push -q "$ref"; docker rmi "$ref"
sdk "print(c.deploy(web).wait_ready(timeout='120s').state); print(c.deploy(idle).state)"
until_ 30 "all serve with Caddy" eval 'answers 1 && answers 2 && answers 4'

say "(8) another program has port 443 of m4; (10) m2 can't write its file"
mx m4 '(openssl s_server -accept 443 -nocert -cipher aNULL >/dev/null 2>&1 </dev/zero &)'; sleep 1; mx m4 'ss -Hltnp "( sport = :443 )"'
mx m2 'mkdir /var/lib/nca/ingress.json'
for m in 1 2 4; do probe $m 100 "$RECORD_OUT/move-$m.txt" & done
sleep 5; bash "$F/source.sh" publish "$UPD/release-B"; bash "$F/cluster.sh" py start
bash "$F/cluster.sh" py wait --version 1.2.6 $EP
until_ 60 "m1 is ours" phase m1 ours; until_ 60 "m4 is ours" phase m4 ours
sleep 30; state 1 2 4; echo "moves m2 began: $(moves m2)"
mx m2 'journalctl -u nca -o cat --no-pager | grep -iE "cannot write|stays with|another try" | cut -c1-200 | sort | uniq -c'
wait; for m in 1 2 4; do echo "m$m: $(outage "$RECORD_OUT/move-$m.txt")"; done
mx m2 'rmdir /var/lib/nca/ingress.json; systemctl restart nca'
until_ 30 "m2 is ours" phase m2 ours

say "(4) the daemon of m4 starts again, then the port is free"
mx m4 'systemctl restart nca'; sleep 12; note 4; mx m4 'pkill openssl'; say "free"
until_ 60 "port 443 is open" mx m4 'ss -Hltnp "( sport = :443 )" | grep -q nca'; sleep 3; note 4

say "(3) the ingress of m1 crashes again and again"
probe 1 60 "$RECORD_OUT/crash-1.txt" & sleep 2
for n in $(seq 25); do phase m1 caddy && break; mx m1 'systemctl kill -s KILL "nca-ingress@*"'; sleep 1.5; done; say "after $n crashes"
until_ 60 "m1 has Caddy back" phase m1 caddy; state 1; wait; outage "$RECORD_OUT/crash-1.txt"

say "(2, 3) the ingress of m2 hangs"
probe 2 90 "$RECORD_OUT/hang-2.txt" & sleep 2
mx m2 'pkill -STOP -f "[n]ca ingress --number"'; say "stopped"; sleep 1.5
until_ 85 "m2 answers" answers 2; until_ 60 "m2 has Caddy back" phase m2 caddy; state 2; wait; outage "$RECORD_OUT/hang-2.txt"
mx m2 'journalctl -u nca -o short-precise --no-pager | grep "proxy::" | tail -8 | cut -c1-240'
for m in m1 m2; do mx $m 'systemctl restart nca'; done
until_ 40 "m1 is ours again" phase m1 ours; until_ 40 "m2 is ours again" phase m2 ours; sleep 2; answers 1 && answers 2 && echo "both answer"

say "(12) Caddy goes: m1 while an app names its image, m2 while its resolver has another tag"
soon='sed -i "0,/{/s//{\"ingress_caddy_stay\":{\"secs\":1,\"nanos\":0},/" /etc/nca/config.json; systemctl restart nca'
gone() { mx $1 'grep -q "\"caddy\":\"gone\"" /var/lib/nca/ingress.json'; }
mx m1 "$soon"; until_ 60 "m1 has no Caddy" gone m1; mx m1 'docker images --format "{{.Repository}}:{{.Tag}}"; ls -d /var/lib/nca/caddy'
sdk "print(c.app('idle').delete())"
mx m2 "docker tag coredns/coredns:1.13.1 mine:1; $soon"; until_ 60 "m2 has no Caddy" gone m2; mx m2 'docker images --format "{{.Repository}}:{{.Tag}}"'

say "(5) m5 gets the role; then its machine starts without a daemon"
cli m1 machine label 0000000000000005 ingress=true >/dev/null; until_ 60 "m5 answers" answers 5
mx m5 'systemctl is-enabled nca-ingress.service nca-ingress-80.socket nca-ingress-443.socket; ls -la /usr/local/libexec/nca /var/lib/private/nca-ingress; systemctl show "nca-ingress@*" -p MemoryMax -p WatchdogUSec -p IPAddressDeny; systemctl disable nca 2>&1'
docker restart -t 30 "$FIX_PREFIX-m5" >/dev/null; say "it is up"
until_ 60 "m5 says something" curl -sS -m 1 -o /dev/null -H 'Host: web.test' http://$P.15/
curl -sS -m 5 -w ' %{http_code}\n' -H 'Host: none.test' http://$P.15/; mx m5 'systemctl is-active nca; systemctl enable --now nca 2>&1'
until_ 60 "m5 answers" answers 5
say "(3) a hang when there is no Caddy"
mx m5 'pkill -STOP -f "[n]ca ingress --number"'; say "stopped"; sleep 1.5; until_ 120 "m5 answers" answers 5; mx m5 'journalctl -o short-precise --no-pager | grep -i "watchdog" | tail -4'
say "(11) m5 loses the role"
cli m1 machine label 0000000000000005 ingress- >/dev/null; sleep 12; state 5; mx m5 'ls -la /var/lib/private/ /var/lib/nca-ingress 2>&1; ss -Hltnp "( sport = :80 or sport = :443 )"'

say "(7) m4 leaves while Caddy's files are there"
mx m4 'ls /var/lib/nca/caddy'; mx m4 'nca machine leave 2>&1'
until_ 120 "m4 left" mx m4 '! ls /var/lib/nca/caddy'; sleep 5
mx m4 'ls /var/lib/nca /etc/systemd/system | grep -E "nca|caddy|ingress"; ls /usr/local/libexec /var/lib/private; docker ps -a --format "{{.Names}}"'
say "as 1.2.5 would have left it"
mx m4 'mkdir -p /var/lib/nca/caddy/data/caddy/certificates/acme-v02.api.letsencrypt.org-directory/old.test; echo x >/var/lib/nca/caddy/data/caddy/certificates/acme-v02.api.letsencrypt.org-directory/old.test/old.test.crt'
cli m1 machine invite --role worker | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])' | docker exec -i "$FIX_PREFIX-m4" nca --json join --peer $P.11:7400 --token-stdin --advertise $P.14:7400 --ingress
until_ 60 "m4 answers" answers 4; mx m4 'cat /var/lib/nca/ingress.json; echo; ls -d /var/lib/nca/caddy; docker ps -a --format "{{.Names}}"'
} 2>&1 | tee "$RECORD_OUT/try.txt"
for m in 1 2 3 4 5; do mx m$m 'journalctl -o short-precise --no-pager' | grep -E 'nca|systemd' >"$RECORD_OUT/m$m.journal.txt" 2>&1; done
bash "$F/cluster.sh" down
exit 0
