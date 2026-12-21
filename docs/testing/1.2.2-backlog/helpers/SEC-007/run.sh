#!/usr/bin/env bash
# SEC-007: the cluster port speaks only TLS 1.2 or later.
# Usage (all from the clone, in WSL):
#   export LIVE_PREFIX=nca-bl-sec007 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9 NCA_BIN=~/nca123/rel/nca-e7c08286
#   ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
#   bash run.sh OUT tools          # tools container without a route out, reference server, terminator
#   bash run.sh OUT reference      # positive control
#   bash run.sh OUT phase before   # every machine: TLS, plain HTTP, listeners
#   bash run.sh OUT restart        # restart the daemon of every machine once
#   bash run.sh OUT phase after
#   bash run.sh OUT control        # negative control: terminator that allows TLS 1.0
#   bash run.sh OUT down
# The image is pinned by digest. testssl.sh has no network except the lab network.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUT="$(realpath -m "${1:?usage: run.sh OUT_DIR step [arg]}")"
STEP=${2:?step}
ARG=${3:-}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
P=$LIVE_PREFIX
SS=$LIVE_SUBNET_PREFIX
IMG=drwetter/testssl.sh@sha256:4d416222ad11e88e16c715e99ebb159a8f535e2f052dd722099e0a3955202e82
TOOLS=$P-tools
PY=${PY:-$HOME/.local/bin/python3.13}
mkdir -p "$OUT"
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail

TARGETS=(--target "m1:$SS.11:controller" --target "m2:$SS.12:controller" --target "m4:$SS.14:controller" --target "m3:$SS.13:worker")
PLAIN=(--target "m1:$SS.11" --target "m2:$SS.12" --target "m4:$SS.14" --target "m3:$SS.13")

case $STEP in
tools)
    {
        echo "date $(date -u +%FT%TZ); host $(uname -srm); $(uptime)"
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        docker rm -f "$TOOLS" "$P-ref" "$P-term" >/dev/null 2>&1
        docker pull "$IMG" 2>&1 | tail -2
        docker run -d --name "$TOOLS" --network "$P-net" --ip "$SS.42" --entrypoint sleep "$IMG" infinity >/dev/null
        # No route out of the lab network: the only route left is the connected subnet.
        docker run --rm --network "container:$TOOLS" --cap-add NET_ADMIN alpine:3.20 ip route del default
        echo "== routes of the tools container (the only way out is the lab subnet)"
        docker exec "$TOOLS" cat /proc/net/route
        echo "== outside reach attempts, expected to fail"
        docker exec "$TOOLS" curl -sS -m 5 -o /dev/null -w '%{http_code}\n' https://example.com 2>&1
        docker exec "$TOOLS" curl -sS -m 5 -o /dev/null -w '%{http_code}\n' http://1.1.1.1 2>&1
        echo "== versions"
        docker image inspect "$IMG" --format 'image {{.Id}} {{index .RepoDigests 0}} created {{.Created}}'
        docker exec "$TOOLS" /home/testssl/testssl.sh --version 2>&1 | sed 's/\x1b\[[0-9;]*m//g' | grep -E "version|OpenSSL|built|bash"
        docker exec "$TOOLS" openssl version
        docker exec -e OPENSSL_CONF=/dev/null "$TOOLS" /home/testssl/bin/openssl.Linux.x86_64 version -a | head -3
        docker exec "$TOOLS" sh -c 'sha256sum /home/testssl/bin/openssl.Linux.x86_64 /home/testssl/testssl.sh'
        docker exec "$TOOLS" socat -V | sed -n 2p
        echo "host: $(openssl version); $(curl --version | head -1); docker $(docker version --format '{{.Server.Version}}'); $($PY --version)"
        docker exec "$P-m1" nca --version
        # Reference server: the bundled OpenSSL as a server, everything enabled including SSLv3.
        docker run -d --name "$P-ref" --network "$P-net" --ip "$SS.40" --entrypoint bash "$IMG" -c '
            openssl req -x509 -newkey rsa:2048 -nodes -keyout /tmp/k.pem -out /tmp/c.pem -subj /CN=ref -days 2 -sha256 -addext subjectAltName=IP:'"$SS"'.40,DNS:nca-peer 2>/dev/null
            export OPENSSL_CONF=/dev/null
            exec /home/testssl/bin/openssl.Linux.x86_64 s_server -accept 7400 -cert /tmp/c.pem -key /tmp/k.pem -www -cipher "ALL:@STRENGTH"' >/dev/null
        # Terminator for the negative control: terminates TLS (1.0 to 1.3) and forwards to m1's real port.
        docker run -d --name "$P-term" --network "$P-net" --ip "$SS.41" --entrypoint bash "$IMG" -c '
            openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout /tmp/k.pem -out /tmp/c.pem -subj /CN=term -days 2 -sha256 -addext subjectAltName=IP:'"$SS"'.41,DNS:nca-peer 2>/dev/null
            exec socat OPENSSL-LISTEN:7400,reuseaddr,fork,cert=/tmp/c.pem,key=/tmp/k.pem,verify=0,openssl-min-proto-version=TLS1,openssl-max-proto-version=TLS1.3,cipher="ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-ECDSA-AES128-SHA:ECDHE-ECDSA-AES256-SHA:@SECLEVEL=0" OPENSSL:'"$SS"'.11:7400,verify=0' >/dev/null
        sleep 4
        docker cp "$P-ref:/tmp/c.pem" "$OUT/ref-ca.pem"
        docker cp "$P-term:/tmp/c.pem" "$OUT/term-ca.pem"
        docker cp "$P-m1:/var/lib/nca/tls/ca.pem" "$OUT/cluster-ca.pem"
        docker cp "$P-m3:/var/lib/nca/tls/ca.pem" "$OUT/m3-tls-ca.pem"
        sha256sum "$OUT"/*.pem
    } 2>&1 | tee "$OUT/tools.txt"
    ;;
reference)
    mkdir -p "$OUT/reference"
    "$PY" "$SELF/check.py" --tools "$TOOLS" --label reference --ca "$OUT/ref-ca.pem" --out "$OUT/reference" \
        --expect-weak --target "ref:$SS.40:reference" 2>&1 | tee "$OUT/reference/run.log"
    ;;
phase)
    D="$OUT/$ARG"
    mkdir -p "$D"
    {
        echo "phase $ARG started $(date -u +%FT%TZ); $(uptime)"
        for m in m1 m2 m3 m4; do
            echo "$m: $(docker exec "$P-$m" systemctl show nca -p MainPID -p ActiveEnterTimestamp | tr '\n' ' ')"
        done
        "$PY" "$SELF/check.py" --tools "$TOOLS" --label "$ARG" --ca "$OUT/cluster-ca.pem" --out "$D" --sni nca-peer "${TARGETS[@]}"
        echo "check.py exit $?"
        "$PY" "$SELF/plain.py" --out "$D" --label "$ARG" "${PLAIN[@]}"
        echo "plain.py exit $?"
        "$PY" "$SELF/ports.py" --prefix "$P" --out "$D" --label "$ARG" "${PLAIN[@]}"
        echo "ports.py exit $?"
        echo "phase $ARG finished $(date -u +%FT%TZ); $(uptime)"
    } 2>&1 | tee "$D/run.log"
    ;;
restart)
    {
        echo "restart started $(date -u +%FT%TZ); $(uptime)"
        for m in m1 m2 m4 m3; do
            before=$(docker exec "$P-$m" systemctl show nca -p MainPID --value)
            mx "$m" systemctl restart nca
            wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock
            wait_until 120 "four active machines after restarting $m" active
            echo "$m: MainPID $before -> $(docker exec "$P-$m" systemctl show nca -p MainPID --value); $(docker exec "$P-$m" systemctl show nca -p ActiveEnterTimestamp)"
        done
        echo "restart finished $(date -u +%FT%TZ); $(uptime)"
    } 2>&1 | tee "$OUT/restart.log"
    ;;
enum)
    # The one-suite-per-handshake enumeration alone, with the fixed parser, against the testssl.sh text
    # already saved by the phase (after, control).
    D="$OUT/$ARG"
    if [ "$ARG" = control ]; then
        "$PY" "$SELF/check.py" --tools "$TOOLS" --label control --ca "$OUT/term-ca.pem" --out "$D" --enum-only --sni nca-peer \
            --target "term:$SS.41:terminator" 2>&1 | tee -a "$D/run.log"
    else
        "$PY" "$SELF/check.py" --tools "$TOOLS" --label "$ARG" --ca "$OUT/cluster-ca.pem" --out "$D" --enum-only --sni nca-peer "${TARGETS[@]}" 2>&1 | tee -a "$D/run.log"
    fi
    ;;
control)
    mkdir -p "$OUT/control"
    "$PY" "$SELF/check.py" --tools "$TOOLS" --label control --ca "$OUT/term-ca.pem" --out "$OUT/control" \
        --sni nca-peer --target "term:$SS.41:terminator" 2>&1 | tee "$OUT/control/run.log"
    ;;
down)
    docker rm -f "$TOOLS" "$P-ref" "$P-term" >/dev/null 2>&1
    ;;
*) echo "unknown step $STEP" >&2; exit 2 ;;
esac
