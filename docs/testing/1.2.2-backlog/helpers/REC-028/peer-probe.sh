#!/usr/bin/env bash
# REC-028: one direct call from machine 1 of the old cluster, with its old certificate, to the peer port of machines of the
# restored cluster, and the same call to machine 3 (old cluster) as the positive control of the probe.
# Run inside machine 1:   docker exec -i <prefix>-m1 bash -s -- RESTORED_IP... < peer-probe.sh   (env OLD_PEER=<m3 ip>)
# The certificate, key and CA are read from machine 1's local.db into a temporary directory that is removed on exit;
# nothing of them is printed.
set -u
T=$(mktemp -d /tmp/probe.XXXXXX)
trap 'rm -rf "$T"' EXIT
for k in cert.pem key.pem ca.pem; do
    sqlite3 -noheader /var/lib/nca/local.db "select cast(value as text) from identity where key='$k'" >"$T/$k"
done
chmod 600 "$T"/*
echo "old certificate: $(openssl x509 -in "$T/cert.pem" -noout -subject 2>&1 | tr '\n' ' ')"
echo "old CA: $(openssl x509 -in "$T/ca.pem" -noout -subject -fingerprint -sha256 2>&1 | tr '\n' ' ')"
VER=${NCA_VERSION:-1.2.2}
for ip in "$@"; do
    echo "== $ip (a) machine 1 checks the server certificate of $ip against its old CA (openssl s_client -verify_return_error)"
    echo | timeout 12 openssl s_client -connect "$ip:7400" -cert "$T/cert.pem" -key "$T/key.pem" -CAfile "$T/ca.pem" \
        -verify_return_error 2>&1 | grep -E "^(verify|Verification|depth|CONNECTED|.*error|.*alert)" | head -6
    echo "(a) exit ${PIPESTATUS[1]}"
    rm -f "$T/body"
    echo "== $ip (b) server check switched off, old client certificate, POST /peer/v1/raft with the version header"
    timeout 15 curl -sk -m 12 -v --cert "$T/cert.pem" --key "$T/key.pem" -X POST -H 'content-type: application/json' \
        -H "x-nca-daemon-version: $VER" -d '{}' -o "$T/body" -w 'http_code=%{http_code}\n' "https://$ip:7400/peer/v1/raft" 2>&1 |
        grep -iE "alert|SSL|TLS.*(error|fail)|http_code|HTTP/1|Connection reset|reset by peer|unknown ca|bad certificate" | head -8
    echo "(b) curl exit ${PIPESTATUS[0]}; body: $(head -c 200 "$T/body" 2>/dev/null)"
    rm -f "$T/body"
    echo "== $ip (c) no client certificate (anonymous), GET /peer/v1/ping"
    timeout 15 curl -sk -m 12 -H "x-nca-daemon-version: $VER" -o "$T/body" -w 'http_code=%{http_code}\n' "https://$ip:7400/peer/v1/ping" 2>&1 | head -3
    echo "(c) curl exit ${PIPESTATUS[0]}; body: $(head -c 200 "$T/body" 2>/dev/null)"
done
if [ -n "${OLD_PEER:-}" ]; then
    rm -f "$T/body"
    echo "== $OLD_PEER (control) old certificate and old CA, GET /peer/v1/ping to machine 3 of the old cluster"
    timeout 15 curl -s -m 12 --cert "$T/cert.pem" --key "$T/key.pem" --cacert "$T/ca.pem" -H "x-nca-daemon-version: $VER" \
        -o "$T/body" -w 'http_code=%{http_code}\n' "https://$OLD_PEER:7400/peer/v1/ping" 2>&1 | head -3
    echo "(control) curl exit ${PIPESTATUS[0]}; body: $(head -c 200 "$T/body" 2>/dev/null)"
fi
