#!/usr/bin/env bash
# PYCOR-028 live step: record the deliveries of a webhook and the events cluster.watch() yields at the same time.
# Needs a live cluster (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported; `live prepare && live enroll` done).
# Usage: bash live.sh           writes fixtures/ next to this file and the logs under evidence/assets/PYCOR-028/
#
# The receiver is an HTTPS server in the client container (172.31.<n>.30:9443) with a leaf certificate issued by a
# throwaway test CA. The CA is installed in the system trust store of each machine (the daemon reads the system roots
# for webhook deliveries; no TLS check of the product is changed). The signing key is a plain test value.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
LIVE=~/nca123/bin/live
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
WORK=$HOME/nca123/live-$LIVE_PREFIX
ASSETS=$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-028
FIX=$HERE/fixtures
CLIENT=$LIVE_PREFIX-client
CLIENT_IP=$LIVE_SUBNET_PREFIX.30
KEY=test-signing-key-pycor028
mkdir -p "$ASSETS" "$FIX" "$WORK/pki"
log() { printf '[%s] %s\n' "$(date +%T)" "$*" | tee -a "$ASSETS/live.log"; }
: >"$ASSETS/live.log"
log "uptime: $(uptime)"
log "daemon: $($LIVE cli m1 --version 2>&1 | head -1)  sha256 $(cut -d' ' -f1 "$WORK/candidate.sha256")"

# 1. test CA and a leaf for the client container's address
cd "$WORK/pki"
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=pycor028-test-ca \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1
printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >ext
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=pycor028-receiver >/dev/null 2>&1
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1
for m in m1 m2 m3 m4; do
    docker cp ca.crt "$LIVE_PREFIX-$m:/usr/local/share/ca-certificates/pycor028-test-ca.crt"
    docker exec "$LIVE_PREFIX-$m" update-ca-certificates >/dev/null 2>&1
done
log "test CA installed in the system store of m1 m2 m3 m4"

# 2. the receiver and the watch, in the client container
docker exec "$CLIENT" sh -c 'rm -rf /tmp/pki /tmp/hooks /tmp/p28; mkdir -p /tmp/pki /tmp/hooks /tmp/p28'
docker cp srv.crt "$CLIENT:/tmp/pki/srv.crt"
docker cp srv.key "$CLIENT:/tmp/pki/srv.key"
for f in receiver.py watch.py drive.py; do docker cp "$HERE/$f" "$CLIENT:/tmp/p28/$f"; done
cd "$REPO"
KEYFILE=$WORK/api_key
ENVS=(-e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$LIVE_SUBNET_PREFIX.11:7400" -e "NCA_API_KEY=$(cat "$KEYFILE")" -e "NCA_FIXTURE_IMAGE=$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable")
docker exec -d "${ENVS[@]}" "$CLIENT" python3 /tmp/p28/receiver.py "$KEY"
docker exec -d "${ENVS[@]}" "$CLIENT" sh -c 'python3 /tmp/p28/watch.py 2>/tmp/hooks/watch.err'
for _ in $(seq 30); do docker exec "$CLIENT" test -e /tmp/hooks/ready -a -e /tmp/hooks/watch-ready && break; sleep 1; done
docker exec "$CLIENT" test -e /tmp/hooks/ready -a -e /tmp/hooks/watch-ready
log "receiver listening on $CLIENT_IP:9443 and cluster.watch() running"

# 3. register the webhook and cause events
timeout 900 docker exec "${ENVS[@]}" "$CLIENT" python3 /tmp/p28/drive.py "$KEY" "https://$CLIENT_IP:9443/hook" 2>&1 | tee "$ASSETS/drive.log"

# 4. let the last deliveries land, then copy the records out
sleep 20
docker cp "$CLIENT:/tmp/hooks/deliveries.jsonl" "$FIX/deliveries.jsonl"
docker cp "$CLIENT:/tmp/hooks/watch.jsonl" "$ASSETS/watch.jsonl"
log "deliveries recorded: $(wc -l <"$FIX/deliveries.jsonl")  events watched: $(wc -l <"$ASSETS/watch.jsonl")"
log "uptime at the end: $(uptime)"
