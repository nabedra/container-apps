#!/usr/bin/env bash
# VING-003, one cluster: run.sh KIND OUT. Needs the signed releases of the 1.2.4 update fixture in $UPD
# (aws.sh makes them), $POD, $LOAD and $REACH (the three Go programs), and Docker. KIND:
#   product  the move of sentences (1) to (5), after 10 minutes of proof that the start runs clean and two
#            self-tests of the judge (Caddy restarted, Caddy killed)
#   second   the second cluster of sentence (6): b.nca.test points at m2 only
# The update itself is update.sh. Outputs go to OUT; judge.py reads them.
# One controller (m1) and two workers (m2, the second ingress machine, and m3): with three controllers,
# 1.2.5 itself updates nothing while one of them is off (it keeps a majority of voters), and sentence (1)
# could not be set up. (With two controllers 1.2.5 keeps one voter, which the fixture does not expect.)
set -euo pipefail
KIND=$1 OUT=$(mkdir -p "$2" && cd "$2" && pwd)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
FIXTURE=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
export FIX_PREFIX=nca-128t-c FIX_SUBNET=172.31.231 ACME_PREFIX=nca-128t-acme
export LIVE_CPUS=4 LIVE_MEMORY=6g PYTHONDONTWRITEBYTECODE=1
export FIX_UPD=$UPD LIVE_CADDY=yes # the machines start on 1.2.5, so they get the images of its ingress
WORK=$HOME/nca127/live-$FIX_PREFIX
NET=$FIX_PREFIX-net
IP1=$FIX_SUBNET.11 IP2=$FIX_SUBNET.12
STEADY=${STEADY:-600} AFTER=${AFTER:-300} STAY=150
[ "$KIND" = product ] || STEADY=60
# shellcheck source=/dev/null
source "$ROOT/docs/testing/1.2.6/daemon/helpers/shared/acme/fixture.sh"

fix() { case $1 in source) shift; bash "$FIXTURE/source.sh" "$@" ;; *) bash "$FIXTURE/cluster.sh" "$@" ;; esac; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$FIX_PREFIX-$m" "$@"; }
# (Not date's %3N: the date of Ubuntu 26.04 drops the leading zeros of the milliseconds.)
mark() { local LC_ALL=C; printf '{"t": %s, "mark": "%s"}\n' "$EPOCHREALTIME" "$1" | tee -a "$OUT/marks.jsonl"; }
observe() { python3 -I "$HERE/observe.py" "$FIX_PREFIX" "$OUT/machines.tsv" "$OUT/observe-$1.json" | sed "s/^/observe $1: /"; }
sdk() { # a container with the SDK and these scripts, on the cluster's network
    docker run --rm --user "$(id -u):$(id -g)" --network "$NET" -v "$ROOT/sdk/python:/sdk:ro" -v "$HERE:/check:ro" \
        -v "$WORK/api_key:/key:ro" -v "$WORK/certs:/certs:ro" -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 \
        python:3.11-slim-bookworm python -u /check/app.py "https://$IP1:7400" /key "$IMAGE" "$@"
}

WATCHERS=()
LOADING=
stop_load() {
    [ -n "$LOADING" ] || return 0
    kill -TERM "$LOADING" 2>/dev/null || true
    wait "$LOADING" 2>/dev/null || true
    LOADING=
}
cleanup() {
    local code=$?
    set +e
    stop_load
    [ ${#WATCHERS[@]} = 0 ] || kill "${WATCHERS[@]}" 2>/dev/null
    [ -d "$WORK/acme/state" ] && acme_log --json >"$OUT/acme.json" 2>/dev/null
    acme_stop
    fix down >"$OUT/down.log" 2>&1
    rm -rf "$WORK/certs" "$WORK/acme"
    mark "torn-down"
    exit $code
}
trap cleanup EXIT

rm -f "$OUT/marks.jsonl" "$OUT/update.log"
mark "begin"
fix down >/dev/null 2>&1 || true
acme_stop
docker network inspect "$NET" >/dev/null 2>&1 ||
    docker network create --subnet "$FIX_SUBNET.0/24" --gateway "$FIX_SUBNET.1" "$NET" >/dev/null
mkdir -p "$WORK/certs"
acme_start "$NET" "$FIX_SUBNET.50" "$FIX_SUBNET.51" "$WORK/acme"
mark "acme-up"

# Caddy keeps its default authority (acme-v02.api.letsencrypt.org is the fixture here). The fixture's root
# is put into its image before the machines load it, so that no recreation of the container loses it, and
# where added roots belong: Caddy rebuilds the bundle from there when it installs the root of its internal
# certificates, and a root only appended to the bundle is gone for every Caddy process started afterwards.
docker image inspect nca-128t-caddy:orig >/dev/null 2>&1 ||
    { docker pull -q caddy:2.11.3 >/dev/null && docker tag caddy:2.11.3 nca-128t-caddy:orig; }
docker image inspect coredns/coredns:1.13.1 >/dev/null 2>&1 || docker pull -q coredns/coredns:1.13.1 >/dev/null
mkdir -p "$WORK/caddy" && cp "$WORK/acme/ca.pem" "$WORK/caddy/root.pem"
printf 'FROM nca-128t-caddy:orig\nCOPY root.pem /usr/local/share/ca-certificates/nca-acme-check.crt\nRUN update-ca-certificates\n' \
    >"$WORK/caddy/Dockerfile"
docker build -q -t caddy:2.11.3 "$WORK/caddy" >/dev/null

fix up --manual --controllers 1 --workers 2 --ingress m2 --binary "$UPD/A" --serve "$UPD/release-A" 2>&1 | tee "$OUT/up.log" ||
    { grep -viE 'key|token|secret' "$WORK/fixture.log" | tail -n 25 | cut -c1-300; exit 1; }
cp "$WORK/machines.tsv" "$OUT/machines.tsv"
mark "cluster-up"
# m3 runs no ingress: the fixture preloaded the two images there, which the product never did.
mx m3 sh -c 'docker rmi caddy:2.11.3 coredns/coredns:1.13.1 >/dev/null 2>&1 || true'

# The app behind the ingress, in the fixture's registry.
push=$(cat "$WORK/registry-push-ref")
mkdir -p "$WORK/pod" && cp "$POD" "$WORK/pod/pod"
printf 'FROM scratch\nCOPY pod /pod\nENTRYPOINT ["/pod"]\n' >"$WORK/pod/Dockerfile"
docker build -q -t "${push%/live/*}/live/echo:1" "$WORK/pod" >/dev/null
docker push -q "${push%/live/*}/live/echo:1" >/dev/null
IMAGE=$FIX_SUBNET.29:5000/live/echo:1

# Every machine resolves through the fixture and trusts its front.
for m in m1 m2 m3; do acme_point "$FIX_PREFIX-$m"; acme_trust "$FIX_PREFIX-$m"; done
# Whatever a Caddy resolves, it can only reach the test authority: its machine refuses every TLS connection
# that would leave the test network. (An ingress machine is never stopped, so the rule stays to the end.)
for m in m1 m2; do
    mx "$m" iptables -I OUTPUT -o eth0 -p tcp --dport 443 ! -d "$FIX_SUBNET.0/24" -j REJECT --reject-with tcp-reset
done
# A container keeps the resolver it started with, so Caddy is restarted. It must never ask a real
# authority: no route is deployed before each Caddy resolves through the fixture.
caddy_resolves_here() { # MACHINE
    mx "$1" docker exec nca-caddy grep -m1 nameserver /etc/resolv.conf | grep -qx "nameserver $FIX_SUBNET.50"
}
# An address of the documentation range: refused at once with the rule, never answered without it.
caddy_is_closed_in() { # MACHINE
    mx "$1" docker exec nca-caddy sh -c 'wget -T 5 -O /dev/null https://192.0.2.1/ 2>&1 | grep -q "Connection refused"'
}
for m in m1 m2; do
    for _ in $(seq 60); do mx "$m" sh -c 'docker ps --format "{{.Names}}" | grep -qx nca-caddy' && break; sleep 2; done
    mx "$m" docker restart -t 5 nca-caddy >/dev/null
    caddy_resolves_here "$m" || { echo "Caddy on $m does not resolve through the fixture: no route is deployed"; exit 1; }
    caddy_is_closed_in "$m" || { echo "Caddy on $m is not closed in the test network: no route is deployed"; exit 1; }
    mx "$m" iptables -Z OUTPUT
    echo "Caddy on $m can reach nothing outside the test network"
done
for m in m1 m2; do
    id=$(awk -F'\t' -v n="$m" '$1 == n { print $2 }' "$OUT/machines.tsv")
    mx m1 nca machine label "$id" edge=1 >/dev/null
done

# The uploaded certificate, by an authority of its own.
(cd "$WORK/certs" &&
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 30 -subj "/CN=nca check upload CA" \
        -keyout ca.key -out ca.pem -addext basicConstraints=critical,CA:TRUE 2>/dev/null &&
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=up.nca.test" -keyout up.key -out up.csr 2>/dev/null &&
    printf 'subjectAltName=DNS:up.nca.test\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' >up.ext &&
    openssl x509 -req -in up.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 30 -extfile up.ext -out up.pem 2>/dev/null &&
    chmod 644 up.key up.pem ca.pem)

# Each Caddy of 1.2.5 orders for itself and answers only its own checks, so the names point at one ingress
# machine at a time until it has its certificates, and at both afterwards. In the second cluster
# b.nca.test points at m2 only, from start to end (reading VING-003 (6)): m1 never gets a certificate.
if [ "$KIND" = product ]; then
    FIRST=(a.nca.test b.nca.test) SHARED_NAMES=(a b up in)
else
    FIRST=(a.nca.test) SHARED_NAMES=(a up in)
    acme_dns b.nca.test A "$IP2"
fi
for d in "${SHARED_NAMES[@]}"; do acme_dns "$d.nca.test" A "$IP1"; done
# Let's Encrypt's staging server answers (it is the same Pebble) only while the start is set up: after a
# failed order Caddy goes back to its real authority only once a try on staging has worked, and m2's
# Caddy fails at first. It is taken away again before the load starts.
STAGING=acme-staging-v02.api.letsencrypt.org
acme_dns "$STAGING" A "$FIX_SUBNET.50"
sdk /certs 2>&1 | tee "$OUT/deploy.log"
mark "deployed"
has_cert() { # IP DOMAIN: it serves a certificate of the authority that verifies and names the domain
    echo | timeout 10 openssl s_client -connect "$1:443" -servername "$2" -CAfile "$WORK/acme/issuer-root.pem" \
        -verify_return_error -verify_hostname "$2" >/dev/null 2>&1
}
wait_cert() { # MACHINE IP SECONDS DOMAIN...
    local m=$1 ip=$2 end=$((SECONDS + $3)) began=$SECONDS d
    shift 3
    for d in "$@"; do
        until has_cert "$ip" "$d"; do
            [ $SECONDS -lt $end ] || { echo "no certificate for $d on $m"; acme_log | tail -40; return 1; }
            sleep 3
        done
    done
    echo "certificates for $* on $m after $((SECONDS - began)) s"
}
caddy_sees() { # MACHINE: how its Caddy resolves and what it last complained about, for a failed start
    mx "$1" sh -c 'echo "machine: $(grep nameserver /etc/resolv.conf)"
        docker exec nca-caddy sh -c "echo caddy: \$(grep nameserver /etc/resolv.conf)"
        docker logs nca-caddy 2>&1 | grep -E "\"level\":\"error\"" | grep -v PRIVATE | tail -4' | cut -c1-400 || true
}
wait_cert m1 "$IP1" 300 "${FIRST[@]}" || { caddy_sees m1; exit 1; }
for d in "${FIRST[@]}"; do acme_dns "$d" A "$IP2"; done
# m2's Caddy failed while the names pointed at m1. It is left running: it tries again a minute later.
wait_cert m2 "$IP2" 600 a.nca.test b.nca.test || { caddy_sees m2; exit 1; }
for d in "${SHARED_NAMES[@]}"; do acme_dns "$d.nca.test" A "$IP1" "$IP2"; done
acme_nx "$STAGING"
mark "certificates"

mx m1 cat /var/lib/nca/caddy/data/caddy/pki/authorities/local/root.crt >"$WORK/certs/m1local.pem"
mx m2 cat /var/lib/nca/caddy/data/caddy/pki/authorities/local/root.crt >"$WORK/certs/m2local.pem"
observe before

sudo sysctl -q -w net.ipv4.tcp_tw_reuse=1 net.ipv4.ip_local_port_range="1024 65535"
ulimit -n 65536 2>/dev/null || sudo prlimit --pid $$ --nofile=65536:65536
skip=()
[ "$KIND" = product ] || skip=(-skip m1/b.nca.test)
"$LOAD" -machines "m1=$IP1,m2=$IP2" -domains a.nca.test,b.nca.test,up.nca.test,in.nca.test "${skip[@]}" \
    -roots "pebble=$WORK/acme/issuer-root.pem,upload=$WORK/certs/ca.pem,m1local=$WORK/certs/m1local.pem,m2local=$WORK/certs/m2local.pem" \
    -out "$OUT/load.jsonl" 2>"$OUT/load.err" &
LOADING=$!
mark "load-start"
sleep 30
mark "steady-start"
sleep "$STEADY"
mark "steady-end"
echo "load average $(cut -d' ' -f1-3 /proc/loadavg)"

if [ "$KIND" = product ]; then
    # Two faults on m2 that the judge has to see, and only on m2. The 15 s after each let requests that
    # began in the window end.
    sleep 15
    mark "restart-start"
    mx m2 docker restart -t 5 nca-caddy >/dev/null
    sleep 10
    mark "restart-end"
    sleep 20
    mark "kill-start"
    mx m2 sh -c 'docker kill -s KILL nca-caddy >/dev/null; sleep 1; docker start nca-caddy >/dev/null'
    sleep 10
    mark "kill-end"
    sleep 30
fi

# Sentence (4) reads the authority's log: that says something only if each Caddy can still reach the
# authority when the move begins. A Caddy that was restarted may not.
# shellcheck source=/dev/null
source "$HERE/reach.sh"
for m in m1 m2; do
    if caddy_reaches "$m"; then echo "$m yes"; else echo "$m no"; fi
done 2> >(tee "$OUT/caddy-reach-errors.txt" >&2) |
    tee "$OUT/caddy-reaches.txt" | sed 's/^/Caddy reaches the authority: /'

# shellcheck source=/dev/null
source "$HERE/update.sh"
moved=0
move || moved=$?
echo "move: $moved"
stop_load
for m in m1 m2; do
    echo "$m $(mx "$m" iptables -vnxL OUTPUT | awk '/tcp-reset/ { print $1 }')"
done | tee "$OUT/outside.txt" | sed 's/^/packets that tried to leave the test network for port 443, refused: /'
tail -n 1 "$OUT/load.jsonl" | grep -q '"stop"' || { echo "the load did not end cleanly"; cat "$OUT/load.err"; }
# What reached the pods (reading (3)): the logs of the app's containers, on the two machines that hold them.
for m in m1 m2; do
    mx "$m" sh -c 'for c in $(docker ps -a --format "{{.Names}}" | grep "^nca-web-"); do docker logs "$c" 2>&1; done' \
        >"$OUT/pods-$m.log" || echo "no pod logs of $m"
    echo "pod log of $m: $(wc -l <"$OUT/pods-$m.log") requests on kept connections"
done

# The positive control of sentence (4): "no order" means something only if the cluster can order here.
if [ "$KIND" = product ] && [ "$moved" = 0 ]; then
    acme_dns c.nca.test A "$IP1"
    order_after=$EPOCHREALTIME
    mark "positive-order-start"
    sdk --extra c.nca.test 2>&1 | tail -n 3 | cut -c1-300 || echo "the positive control deploy did not finish"
    if within 180 acme_order_after c.nca.test "$order_after"; then
        mark "positive-order-observed"
        echo "c.nca.test was ordered after the move"
    else
        echo "no order for c.nca.test after the positive control began"
    fi
fi
