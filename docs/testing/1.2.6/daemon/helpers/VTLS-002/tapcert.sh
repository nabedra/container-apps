#!/usr/bin/env bash
# A throwaway CA and a certificate for tap.py:  tapcert.sh DIR ADDRESS
# NCA is told to trust DIR/ca.pem with `extra_acme_roots`.
set -euo pipefail
mkdir -p "$1"
cd "$1"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 -subj /CN=tap-ca \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
    -keyout ca.key -out ca.pem 2>/dev/null
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=tap -keyout tap.key -out tap.csr 2>/dev/null
printf 'subjectAltName=IP:%s\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n' "$2" >ext
openssl x509 -req -in tap.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 -extfile ext -out tap.pem 2>/dev/null
chmod 644 ca.pem tap.pem tap.key
rm -f ca.key tap.csr ext ca.srl
