#!/usr/bin/env bash
# PYCOR-026 live delivery on a fresh four-machine cluster (WSL). Needs ~/nca123/bin/live, Docker, openssl.
# The test CA, the receiver key, the certificates and the signing secret live in $WORK, outside the repository,
# and are deleted with the cluster. Usage: bash live.sh   (a few minutes; up to 10 more for certificate.expiring)
set -Eeuo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor026} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/fix-cert}
WORK=$HOME/nca123/live-$LIVE_PREFIX
PKI=$WORK/pki
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-026/live"
live=$HOME/nca123/bin/live
mkdir -p "$OUT" "$PKI"; chmod 700 "$PKI"
cleanup() { $live clean >/dev/null 2>&1 || true; rm -rf "$PKI" "$WORK"; }
trap cleanup EXIT
echo "binary $(sha256sum "$NCA_BIN" | cut -d' ' -f1)  uptime $(uptime)" | tee "$OUT/run.log"

$live prepare >>"$OUT/run.log" 2>&1
cd "$PKI"
umask 077
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=PYCOR-026 test CA' \
  -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' -keyout ca.key -out ca.pem 2>/dev/null
leaf() {  # name days subjectAltName serial
  openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$1" -keyout "$1.key" -out "$1.csr" 2>/dev/null
  printf 'subjectAltName=%s\nextendedKeyUsage=serverAuth\n' "$3" >"$1.ext"
  openssl x509 -req -in "$1.csr" -CA ca.pem -CAkey ca.key -set_serial "$4" -days "$2" -extfile "$1.ext" -out "$1.pem" 2>/dev/null
}
leaf srv 2 "IP:$LIVE_SUBNET_PREFIX.30" 11
leaf a 90 "DNS:a.cert.test" 12
leaf b 29 "DNS:b.cert.test" 13
openssl rand -hex 24 >hook.secret
for m in m1 m2 m3 m4; do   # the machines trust the test CA before their daemons start
  docker cp ca.pem "$LIVE_PREFIX-$m:/usr/local/share/ca-certificates/nca-pycor026.crt"
  docker exec "$LIVE_PREFIX-$m" update-ca-certificates >/dev/null
done
$live enroll >>"$OUT/run.log" 2>&1
C=$LIVE_PREFIX-client
docker exec "$C" mkdir -p /tmp/pki
for f in ca.pem a.pem a.key b.pem b.key hook.secret; do docker cp "$f" "$C:/tmp/pki/$f"; done
docker cp srv.pem "$C:/tmp/pki/srv.crt"; docker cp srv.key "$C:/tmp/pki/srv.key"
docker cp "$HERE/recv.py" "$C:/tmp/recv.py"; docker cp "$HERE/deliver.py" "$C:/tmp/deliver.py"
docker exec -d -e PYTHONPATH=/sdk/src "$C" python3 /tmp/recv.py
sleep 2
$live cli m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("cluster:", d.get("machine_count"), "machines, leader", d.get("leader_id"))' | tee -a "$OUT/run.log"
set +e
CX_TIMEOUT=1500 $live client m2 python3 /tmp/deliver.py 2>&1 | tee "$OUT/deliver.log"
code=${PIPESTATUS[0]}
docker exec "$C" cat /tmp/hook.log >"$OUT/hook.log" 2>/dev/null
echo "deliver.py exit code $code" | tee -a "$OUT/run.log"
exit "$code"
