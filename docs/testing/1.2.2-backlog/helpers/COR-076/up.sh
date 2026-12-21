#!/usr/bin/env bash
# COR-076: the cluster with the test DNS server as the host resolver of every machine.
# Usage: up.sh   (env: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, NCA_BIN)
#   1. live prepare: the machines (systemd containers, inner Docker) and the fixture registry, no daemon yet.
#   2. the test authoritative server: a container of its own on the machines' network, <subnet>.40, CoreDNS
#      serving dns/Corefile (zone example.test, zone internal, every other name NXDOMAIN, every query logged).
#   3. /etc/resolv.conf of every machine is replaced by the single line `nameserver <subnet>.40`.
#      The daemon reads it once, when it starts, which is the next step.
#   4. live enroll: installs and starts the daemon on every machine, init and join.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor076} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LIVE=$HOME/nca123/bin/live
DNS_IP=$LIVE_SUBNET_PREFIX.40
$LIVE prepare
docker rm -f "$LIVE_PREFIX-dns" >/dev/null 2>&1 || true
docker run -d --name "$LIVE_PREFIX-dns" --network "$LIVE_PREFIX-net" --ip "$DNS_IP" -v "$HERE/dns:/etc/coredns:ro" \
    --cpus 0.5 --memory 128m coredns/coredns:1.13.1 -conf /etc/coredns/Corefile
sleep 3
python3 "$HERE/dnsq.py" --server "$DNS_IP" --id-base 0x0f00 --timeout 3 A:www.example.test | python3 -c \
    'import json,sys; r=json.load(sys.stdin)["results"][0]; assert r["error"] is None and r["udp"]["rcode"]==0, r; print("test server answers")'
for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" sh -c "printf 'nameserver %s\n' '$DNS_IP' > /etc/resolv.conf"
    printf '%s: ' "$m"; docker exec "$LIVE_PREFIX-$m" cat /etc/resolv.conf
done
$LIVE enroll
