#!/usr/bin/env bash
# A trial beside VTLS-001, not part of the record: does the product find a domain's address by asking the
# domain's own public name servers, and does it fall back to the machine's resolver when it cannot?
# One machine with a way out to the internet, its resolver a public one; Pebble still asks the fixture.
#   public-dns.sh      (on a test machine: $NCA_BIN, $RECORD_OUT)
# example.com and www.example.org are asked about once each. Never a public certificate authority.
# What it writes holds names, no address: seen.txt and dns.txt.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
CLUSTER=$ROOT/docs/testing/1.2.5/daemon/helpers/shared/cluster.sh
export FIX_PREFIX=nca-128t1-dns FIX_SUBNET=172.31.232 PYTHONDONTWRITEBYTECODE=1
export FIX_WORK=$HOME/nca128/live-$FIX_PREFIX
export ACME_PREFIX=$FIX_PREFIX-acme ACME_WORK=$FIX_WORK/acme
export ACME_GATE_IP=$FIX_SUBNET.53 ACME_PEBBLE_IP=$FIX_SUBNET.54
export RESOLVER=1.1.1.1 WAY_OUT=$FIX_PREFIX-wayout WAY_OUT_NET=198.19.232
export CLIENT_IMAGE=${CLIENT_IMAGE:-python:3.11-slim-bookworm}
export DIG=$FIX_PREFIX-dig
# shellcheck source=docs/testing/1.2.6/daemon/helpers/shared/acme/fixture.sh
source "$HERE/../shared/acme/fixture.sh"
OUT=$RECORD_OUT
mkdir -p "$OUT" "$FIX_WORK"
fx() { bash "$CLUSTER" "$@"; }
m1() { docker exec -i "$FIX_PREFIX-m1" "$@"; }
host_iptables() { docker run --rm --privileged --network host nca-live-machine:1 iptables "$@"; }
block() { # -I or -D: what m1 sends to port 53 of anything but the resolver is lost on the way, without an answer
  for proto in udp tcp; do
    host_iptables "$1" DOCKER-USER -s "$WAY_OUT_NET.2" -p $proto --dport 53 ! -d "$RESOLVER" -j DROP
  done
}

finish() {
  block -D >/dev/null 2>&1 || true
  acme_stop
  docker rm -f "$DIG" >/dev/null 2>&1 || true
  docker network disconnect -f "$WAY_OUT" "$FIX_PREFIX-m1" >/dev/null 2>&1 || true
  docker network rm "$WAY_OUT" >/dev/null 2>&1 || true
  fx down 2>&1 | tail -1
}
trap finish EXIT

"$NCA_BIN" --version
fx machines 1 --binary "$NCA_BIN" >"$OUT/machines.log" 2>&1
for i in "$ACME_PEBBLE_IMAGE" "$ACME_PYTHON_IMAGE"; do docker pull -q "$i" >/dev/null; done
acme_start "$FIX_PREFIX-net" "$ACME_GATE_IP" "$ACME_PEBBLE_IP" "$ACME_WORK"
# Pebble's side: both names lead to an address where nothing is, so it never visits the real servers.
acme_dns example.com A "$FIX_SUBNET.200"
acme_dns www.example.org A "$FIX_SUBNET.200"

# The machine's side: a way out to the internet and a public resolver. The authority by /etc/hosts.
docker network create --subnet "$WAY_OUT_NET.0/24" --gateway "$WAY_OUT_NET.1" "$WAY_OUT" >/dev/null
docker network connect --ip "$WAY_OUT_NET.2" "$WAY_OUT" "$FIX_PREFIX-m1"
m1 sh -ec "systemctl disable --quiet --now fix-route.service; ip route replace default via $WAY_OUT_NET.1
  printf 'nameserver %s\n' $RESOLVER >/etc/resolv.conf; echo '$ACME_GATE_IP pebble' >>/etc/hosts"
acme_trust "$FIX_PREFIX-m1"
printf '{"acme_directory": "%s", "extra_acme_roots": ["/etc/nca-acme-root.pem"]}\n' "$ACME_DIRECTORY" |
  m1 sh -c 'mkdir -p /etc/nca && cat >/etc/nca/config.json'
# With two ways out, the machine is told which address is its own.
fx setup m1 -- --advertise "$FIX_SUBNET.11:7400" 2>&1 | sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' >"$OUT/setup.log" ||
  { tail -20 "$OUT/setup.log"; exit 1; }

docker run -d --name "$DIG" --network host debian:trixie-slim sleep 1200 >/dev/null
docker exec "$DIG" sh -c 'apt-get update -qq >/dev/null && apt-get install -qq -y bind9-dnsutils >/dev/null 2>&1'

export API_KEY_FILE=$FIX_WORK/api_key APP_IMAGE=$FIX_SUBNET.29:5000/live/busybox:stable REPO=$ROOT
python3 -I -u "$HERE/public-dns.py" "$OUT" "$HERE" "$(type block host_iptables | grep -v ' is a function')" 2>&1 |
  tee "$OUT/seen.txt"
