#!/usr/bin/env bash
# The takeover of :80 and :443 from a running Caddy, and back, under load.
#   takeover.sh OUT TOY NEW KEPT MODE      MODE: product | early (steer.py before ours opens) | stay (early, and Caddy is not
#                                          stopped) | nosteer (the control:
#                                          Caddy stops without the program)
# Caddy 2.11.3 and CoreDNS run as 1.2.5 runs them, with the config that 1.2.5 renders for one HTTP and one HTTPS
# route with an uploaded certificate (config.py). The "machine" is a container's network, the clients come from
# another network over a veth pair. Root.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=$1 toy=$2 new=$3 kept=$4 mode=$5
n=nca-128c
mkdir -p "$out"; out=$(cd "$out" && pwd); work=$(mktemp -d)
exec > >(tee "$out/steps.log") 2>&1
step() { echo "$(date +%T.%3N) $*"; }
cleanup() {
  kill $(jobs -p) 2>/dev/null || true
  docker rm -f $n-caddy $n-dns $n-net >/dev/null 2>&1 || true
  ip netns del $n-cli 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT
docker rm -f $n-caddy $n-dns $n-net >/dev/null 2>&1 || true

docker run -d --name $n-net --sysctl net.ipv6.conf.all.disable_ipv6=0 --network none busybox:latest sleep 3600 >/dev/null
pid=$(docker inspect -f '{{.State.Pid}}' $n-net)
in_srv() { nsenter -t "$pid" -n "$@"; }
ip netns add $n-cli
ip link add n128c0 type veth peer name n128c1
ip link set n128c0 netns "$pid"; ip link set n128c1 netns $n-cli
in_srv ip addr add 10.99.7.1/24 dev n128c0; in_srv ip addr add fd99:7::1/64 dev n128c0 nodad; in_srv ip link set n128c0 up
c="ip netns exec $n-cli"
$c ip addr add 10.99.7.2/24 dev n128c1; $c ip addr add fd99:7::2/64 dev n128c1 nodad; $c ip link set n128c1 up; $c ip link set lo up
$c sysctl -qw net.ipv4.ip_local_port_range="1024 65535" net.ipv4.tcp_tw_reuse=1
in_srv sysctl -n net.core.somaxconn net.ipv4.tcp_migrate_req net.ipv4.tcp_syncookies | xargs echo "somaxconn, tcp_migrate_req, tcp_syncookies:"

mkdir -p "$work"/{data,config,certs/a1,upstreams}
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 -subj /CN=load.test \
  -addext subjectAltName=DNS:load.test -keyout "$work/certs/a1/key.pem" -out "$work/certs/a1/fullchain.pem" 2>/dev/null
python3 "$here/config.py" uploaded >"$work/config.json"
printf '127.0.0.1 web.upstreams.nca\n' >"$work/upstreams/hosts"
printf 'upstreams.nca:2053 {\n bind 127.0.0.1\n hosts /etc/nca-upstreams/hosts {\n  reload 100ms\n  ttl 1\n  no_reverse\n }\n}\n' >"$work/upstreams/Corefile"
chmod -R a+rX "$work"
nsenter -t "$pid" -n "$toy" pod :18090 &
docker run -d --name $n-dns --network container:$n-net -v "$work/upstreams:/etc/nca-upstreams:ro" \
  coredns/coredns:1.13.1 -conf /etc/nca-upstreams/Corefile >/dev/null
docker run -d --name $n-caddy --network container:$n-net -e XDG_DATA_HOME=/data -e XDG_CONFIG_HOME=/config \
  -v "$work/data:/data" -v "$work/config:/config" -v "$work/certs:/certs:ro" \
  caddy:2.11.3 caddy run --resume >/dev/null
load_config() {
  for _ in $(seq 50); do
    in_srv curl -sf -X POST -H 'Content-Type: application/json' --data-binary @"$work/config.json" http://127.0.0.1:2019/load && return
    sleep 0.2
  done
  docker logs $n-caddy; exit 1
}
load_config
sleep 1
echo "protocols of the listening sockets: $(in_srv ss -lnHM 2>/dev/null | wc -l) MPTCP"
sockets() { in_srv ss -ltnpeH 'sport = :80 or sport = :443' | awk '{print "   ", $1, "Recv-Q="$2, $4, $6, $7, $8, $9, $10}'
  echo "    not yet accepted or half open: $(in_srv ss -tnH state syn-recv 'sport = :80 or sport = :443' | wc -l)"; }
ours() { curl -sf --unix-socket "$work/ours.sock" "http://x/$1"; }
sockets

$c "$toy" load 60 "$new" "$kept" 10.99.7.1 fd99:7::1 >"$out/load.txt" &
loading=$!
sleep 10
steer() { if [ "$mode" = early ] || [ "$mode" = stay ]; then in_srv python3 "$here/steer.py" "$1" 80 443; else ours "steer?i=$1"; fi; }
[ "$mode" != early ] && [ "$mode" != stay ] || step "$(steer 0), Caddy's"
step "ours opens the ports beside Caddy"
nsenter -t "$pid" -n "$toy" ingress ours "$work/ours.sock" "$work/certs/a1/fullchain.pem" "$work/certs/a1/key.pem" & mine=$!
sleep 3; sockets; step "$(ours count) so far"
if [ "$mode" != nosteer ]; then
  step "$(steer 1)"
  sleep 0.2; sockets; sleep 1.8; sockets
fi
if [ "$mode" = stay ]; then
  sleep 20; step "Caddy keeps its connections; a pod is added in the hosts file, without a load"
  printf '127.0.0.1 web.upstreams.nca\n127.0.0.2 web.upstreams.nca\n' >"$work/upstreams/hosts"
  sleep 10; echo "    connections Caddy still holds: $(in_srv ss -tnpH state established '( sport = :80 or sport = :443 )' | grep -c caddy)"
  wait $loading
  echo "    and after the clients left: $(in_srv ss -tnpH state established '( sport = :80 or sport = :443 )' | grep -c caddy || true)"
  step done; cat "$out/load.txt"; exit
fi
step "Caddy is told to stop"
at=$(date +%s%N)
docker kill -s TERM $n-caddy >/dev/null
(docker wait $n-caddy >/dev/null; step "Caddy ended after $(( ($(date +%s%N) - at) / 1000000 )) ms") &
sleep 10; sockets
step "$(ours count)"
if [ "$mode" != nosteer ]; then
  step "$(steer 0)"
  step "Caddy comes back beside ours"
  docker start $n-caddy >/dev/null
  until in_srv curl -sf http://127.0.0.1:2019/config/apps/http/servers/nca_https/listen; do sleep 0.1; done
  step "Caddy is up with its last config"; sockets
  sleep 5
  step "$(steer 1) (Caddy's)"
  sleep 2; sockets
  step "ours: $(ours drain)"
  sleep 3; sockets
fi
wait $loading
docker logs $n-caddy >"$out/caddy.log" 2>&1
step "done"
cat "$out/load.txt"
