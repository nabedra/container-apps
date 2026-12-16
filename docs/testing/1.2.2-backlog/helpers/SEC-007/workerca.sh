#!/usr/bin/env bash
# SEC-007: what a worker presents on 7400 and against which CA it verifies.
# Reads only the PUBLIC worker CA certificate (identity key `worker_ca.pem`) from each
# machine's local.db (read-only); never the key rows. Usage: workerca.sh OUT_DIR   (env: LIVE_PREFIX, LIVE_SUBNET_PREFIX)
set -u
OUT=${1:?out dir}
P=$LIVE_PREFIX
SS=$LIVE_SUBNET_PREFIX
W=$(mktemp -d)
for m in m1 m2 m3 m4; do
    mkdir -p "$W/$m"
    docker exec "$P-$m" sqlite3 -readonly /var/lib/nca/local.db "select value from identity where key='worker_ca.pem'" >"$W/$m/worker-ca.pem"
    docker exec "$P-$m" sqlite3 -readonly /var/lib/nca/local.db "select value from identity where key='ca.pem'" >"$W/$m/ca.pem" 2>/dev/null
    printf '%s: worker_ca.pem in local.db: %s' "$m" "$(openssl x509 -in "$W/$m/worker-ca.pem" -noout -subject -fingerprint -sha256 2>&1 | tr '\n' ' ')"
    echo
done
echo "== what m3 presents on 7400 (no SNI), TLS 1.3, no verification"
openssl s_client -connect "$SS.13:7400" -tls1_3 -showcerts </dev/null 2>/dev/null | awk -v w="$W" '/BEGIN CERT/{n++} n{print > (w "/chain" n ".pem")}'
for i in 1 2; do
    printf 'chain %s: %s' "$i" "$(openssl x509 -in "$W/chain$i.pem" -noout -subject -issuer -fingerprint -sha256 2>&1 | tr '\n' ' ')"
    echo
done
echo "== verification of the leaf m3 presents"
for ca in m1/worker-ca.pem m3/worker-ca.pem m1/ca.pem; do
    printf 'against %s (%s): %s\n' "$ca" "$(openssl x509 -in "$W/$ca" -noout -subject 2>/dev/null | tr '\n' ' ')" \
        "$(openssl verify -x509_strict -CAfile "$W/$ca" -untrusted "$W/chain2.pem" "$W/chain1.pem" 2>&1 | tail -1)"
done
docker cp "$P-m1:/var/lib/nca/tls/ca.pem" "$W/tls-ca.pem"
printf 'against m1 tls/ca.pem (%s): %s\n' "$(openssl x509 -in "$W/tls-ca.pem" -noout -subject | tr '\n' ' ')" \
    "$(openssl verify -x509_strict -CAfile "$W/tls-ca.pem" -untrusted "$W/chain2.pem" "$W/chain1.pem" 2>&1 | tail -1)"
cp "$W/m1/worker-ca.pem" "$OUT/worker-ca.pem"
rm -rf "$W"
