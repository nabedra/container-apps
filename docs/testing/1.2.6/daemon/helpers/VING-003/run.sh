#!/usr/bin/env bash
# VING-003, one cluster: run.sh KIND OUT. Needs the signed releases of the 1.2.4 update fixture in $UPD
# (aws.sh makes them), $POD and $LOAD (the two Go programs), and Docker. KIND:
#   product  the move of sentences (1) to (5), after 10 minutes of proof that the start runs clean and two
#            self-tests of the judge (Caddy restarted, Caddy killed)
#   second   the second cluster of sentence (6)
# The update itself is update.sh. Outputs go to OUT; judge.py reads them.
set -euo pipefail
KIND=$1 OUT=$(mkdir -p "$2" && cd "$2" && pwd)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
FIXTURE=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
export FIX_PREFIX=nca-128t-c FIX_SUBNET=172.31.231 ACME_PREFIX=nca-128t-acme
export LIVE_CPUS=4 LIVE_MEMORY=6g PYTHONDONTWRITEBYTECODE=1
export FIX_UPD=$UPD
WORK=$HOME/nca127/live-$FIX_PREFIX
NET=$FIX_PREFIX-net
IP1=$FIX_SUBNET.11 IP2=$FIX_SUBNET.12
E="--endpoint https://$IP1:7400 --endpoint https://$IP2:7400 --endpoint https://$FIX_SUBNET.13:7400"
STEADY=${STEADY:-600}
# shellcheck source=/dev/null
source "$ROOT/docs/testing/1.2.6/daemon/helpers/shared/acme/fixture.sh"

fix() { case $1 in source) shift; bash "$FIXTURE/source.sh" "$@" ;; *) bash "$FIXTURE/cluster.sh" "$@" ;; esac; }
mx() { local m=$1; shift; timeout 120 docker exec -i "$FIX_PREFIX-$m" "$@"; }
mark() { printf '{"t": %s, "mark": "%s"}\n' "$(date +%s.%3N)" "$1" | tee -a "$OUT/marks.jsonl"; }
observe() { python3 -I "$HERE/observe.py" "$FIX_PREFIX" "$OUT/machines.tsv" "$OUT/observe-$1.json" | sed "s/^/observe $1: /"; }
sdk() { # a container with the SDK and these scripts, on the cluster's network
    docker run --rm --user "$(id -u):$(id -g)" --network "$NET" -v "$ROOT/sdk/python:/sdk:ro" -v "$HERE:/check:ro" \
        -v "$WORK/api_key:/key:ro" -v "$WORK/certs:/certs:ro" -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 \
        python:3.11-slim-bookworm python -u /check/app.py "https://$IP1:7400" /key "$IMAGE" "$@"
}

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
    [ -d "$WORK/acme/state" ] && acme_log --json >"$OUT/acme.json" 2>/dev/null
    acme_stop
    fix down >"$OUT/down.log" 2>&1
    rm -rf "$WORK/certs" "$WORK/acme"
    mark "torn-down"
    exit $code
}
trap cleanup EXIT

rm -f "$OUT/marks.jsonl"
mark "begin"
fix down >/dev/null 2>&1 || true
acme_stop
docker network inspect "$NET" >/dev/null 2>&1 ||
    docker network create --subnet "$FIX_SUBNET.0/24" --gateway "$FIX_SUBNET.1" "$NET" >/dev/null
mkdir -p "$WORK/certs"
acme_start "$NET" "$FIX_SUBNET.50" "$FIX_SUBNET.51" "$WORK/acme"
mark "acme-up"

fix up --manual --controllers 3 --workers 0 --ingress m2 --binary "$UPD/A" --serve "$UPD/release-A" 2>&1 | tee "$OUT/up.log"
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

# Every machine resolves through the fixture and trusts its front; so does Caddy, which keeps its
# default authority (acme-v02.api.letsencrypt.org is the fixture here).
for m in m1 m2 m3; do acme_point "$FIX_PREFIX-$m"; acme_trust "$FIX_PREFIX-$m"; done
# (Not the fixture's acme_trust_caddy: it takes the first name with "caddy", which can be nca-caddy-dns.)
for m in m1 m2; do
    for _ in $(seq 60); do mx "$m" sh -c 'docker ps --format "{{.Names}}" | grep -qx nca-caddy' && break; sleep 2; done
    mx "$m" sh -ec 'docker cp /etc/nca-acme-root.pem nca-caddy:/tmp/root.pem
        docker exec nca-caddy sh -c "cat /tmp/root.pem >>/etc/ssl/certs/ca-certificates.crt"
        docker restart -t 5 nca-caddy >/dev/null'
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
# machine at a time until it has its certificates, and at both afterwards.
for d in a b up in; do acme_dns "$d.nca.test" A "$IP1"; done
sdk /certs 2>&1 | tee "$OUT/deploy.log"
mark "deployed"
has_cert() { # IP DOMAIN: it serves a certificate of the authority that verifies and names the domain
    echo | timeout 10 openssl s_client -connect "$1:443" -servername "$2" -CAfile "$WORK/acme/issuer-root.pem" \
        -verify_return_error -verify_hostname "$2" >/dev/null 2>&1
}
wait_cert() { # MACHINE IP SECONDS
    local end=$((SECONDS + $3)) began=$SECONDS
    until has_cert "$2" a.nca.test && has_cert "$2" b.nca.test; do
        [ $SECONDS -lt $end ] || { echo "no certificates on $1 within $3 s"; acme_log | tail -40; return 1; }
        sleep 3
    done
    echo "certificates on $1 after $((SECONDS - began)) s"
}
wait_cert m1 "$IP1" 300
for d in a b; do acme_dns "$d.nca.test" A "$IP2"; done
# m2's Caddy failed while the names pointed at m1. It is left running: it tries again by itself a minute
# later. (Restarted here, it stopped reaching the fixture: it then made no request at the authority.)
caddy_sees() { # MACHINE: how its Caddy resolves and what it last complained about, for a failed start
    mx "$1" sh -c 'echo "machine: $(grep nameserver /etc/resolv.conf)"
        docker exec nca-caddy sh -c "echo caddy: \$(grep nameserver /etc/resolv.conf); nslookup acme-staging-v02.api.letsencrypt.org 2>&1 | tail -3"
        docker logs nca-caddy 2>&1 | grep -E "\"level\":\"error\"" | grep -v PRIVATE | tail -4' | cut -c1-400 || true
}
wait_cert m2 "$IP2" 900 || { caddy_sees m2; exit 1; }
for d in a b up in; do acme_dns "$d.nca.test" A "$IP1" "$IP2"; done
mark "certificates"

mx m1 cat /var/lib/nca/caddy/data/caddy/pki/authorities/local/root.crt >"$WORK/certs/m1local.pem"
mx m2 cat /var/lib/nca/caddy/data/caddy/pki/authorities/local/root.crt >"$WORK/certs/m2local.pem"
mx m1 docker exec nca-caddy grep -m1 nameserver /etc/resolv.conf | sed 's/^/caddy resolves by: /'
observe before

sudo sysctl -q -w net.ipv4.tcp_tw_reuse=1 net.ipv4.ip_local_port_range="1024 65535"
ulimit -n 65536 2>/dev/null || sudo prlimit --pid $$ --nofile=65536:65536
"$LOAD" -machines "m1=$IP1,m2=$IP2" -domains a.nca.test,b.nca.test,up.nca.test,in.nca.test \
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
for m in m1 m2; do
    if mx "$m" docker exec nca-caddy wget -qO- https://acme-v02.api.letsencrypt.org/directory 2>/dev/null | grep -q newOrder
    then echo "$m yes"; else echo "$m no"; fi
done | tee "$OUT/caddy-reaches.txt" | sed 's/^/Caddy reaches the authority: /'

# shellcheck source=/dev/null
source "$HERE/update.sh"
moved=0
move || moved=$?
echo "move: $moved"
stop_load
tail -n 1 "$OUT/load.jsonl" | grep -q '"stop"' || { echo "the load did not end cleanly"; cat "$OUT/load.err"; }
