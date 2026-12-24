#!/usr/bin/env bash
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/COR-080/egress.sh: no proxy container; the test runs in the ingress process's namespaces, and
# caddy-<machine>.log holds the journal of the ingress units and the daemon.
# COR-080: keep the proxy's certificate requests for test names from leaving the laptop.
#
#   egress.sh start OUT   put an outbound rule inside each machine container (m1, m2, m3), show that it works,
#                         and start a packet capture on the cluster's Docker bridge
#   egress.sh stop OUT    stop the capture and write the counters, the proxy logs and the capture summary to OUT
#
# The rule is in the machine container's own network namespace, which is the namespace of the proxy (the Caddy
# container runs with host networking): OUTPUT jumps to chain NCA_BL_EGRESS, which accepts loopback, the cluster
# subnet, the overlay (100.64.0.0/10) and the inner Docker bridge (10.210.0.0/24) and REJECTs everything else. Every
# name lookup the proxy makes goes to the Docker resolver at 127.0.0.11, which asks the host's resolver
# (10.255.255.254) from the same namespace: that query is rejected too, so the names of Let's Encrypt and ZeroSSL
# resolve to nothing (/etc/resolv.conf names 127.0.0.77, where nothing listens; the first attempt, which left the Docker
# resolver in place, resolved the names through the host and was dropped, see assets/COR-080/block-attempt-1). Nothing is sent to a certificate authority. The counters of the REJECT rule count what the
# proxy tried; the capture on the bridge shows what actually crossed it.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor080} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
mode=${1:?start|stop}
OUT=$(realpath -m "${2:?out dir}")
mkdir -p "$OUT"
NET=$LIVE_PREFIX-net
BR=br-$(docker network inspect "$NET" -f '{{.Id}}' | cut -c1-12)

case $mode in
start)
  for m in m1 m2 m3; do
    docker exec "$(ctr $m)" sh -ec "
      while iptables -D OUTPUT -j NCA_BL_EGRESS 2>/dev/null; do :; done
      while ip6tables -D OUTPUT ! -o lo -j REJECT 2>/dev/null; do :; done
      iptables -N NCA_BL_EGRESS 2>/dev/null || iptables -F NCA_BL_EGRESS
      iptables -A NCA_BL_EGRESS -o lo -j RETURN
      iptables -A NCA_BL_EGRESS -d $SUB.0/24 -j RETURN
      iptables -A NCA_BL_EGRESS -d 100.64.0.0/10 -j RETURN
      iptables -A NCA_BL_EGRESS -d 10.210.0.0/24 -j RETURN
      iptables -A NCA_BL_EGRESS -j REJECT --reject-with icmp-net-unreachable
      iptables -I OUTPUT 1 -j NCA_BL_EGRESS
      ip6tables -I OUTPUT 1 ! -o lo -j REJECT
      printf 'nameserver 127.0.0.77\noptions timeout:1 attempts:1\n' > /etc/resolv.conf
    "
    # the proxy container copies the machine's resolver file when it starts: restart it so that it takes this one
    docker exec "$(ctr $m)" systemctl restart nca-ingress >/dev/null 2>&1 || true
  done
  sleep 6
  {
    echo "# egress rule on each machine container"
    for m in m1 m2 m3; do
      echo "## $m"; docker exec "$(ctr $m)" iptables -vnL OUTPUT --line-numbers
      docker exec "$(ctr $m)" iptables -vnL NCA_BL_EGRESS --line-numbers
      docker exec "$(ctr $m)" ip6tables -vnL OUTPUT --line-numbers
    done
  } >"$OUT/egress-rules.txt" 2>&1
  # the capture starts first, so that the tests of the rule are in it as well
  sudo -n rm -f /tmp/cor080-bridge.pcap /tmp/cor080-tcpdump.pid /tmp/cor080-tcpdump.log
  sudo -n sh -c "nohup tcpdump -i $BR -n -U -s 160 -w /tmp/cor080-bridge.pcap 'not arp' >/tmp/cor080-tcpdump.log 2>&1 & echo \$! >/tmp/cor080-tcpdump.pid"
  sleep 2
  {
    echo "# capture on $BR started $(date -u +%FT%T.%NZ), tcpdump pid $(cat /tmp/cor080-tcpdump.pid)"
    echo "# tests of the rule: each must fail"
    for m in m1 m2; do
      for name in acme-v02.api.letsencrypt.org acme-staging-v02.api.letsencrypt.org acme.zerossl.com; do
        printf '%s: getent hosts %s -> ' "$m" "$name"
        docker exec "$(ctr $m)" sh -c "timeout 15 getent hosts $name; echo exit=\$?" 2>&1 | tr '\n' ' '; echo
      done
      printf '%s: TCP connect 1.1.1.1:443 from the machine -> ' "$m"
      docker exec "$(ctr $m)" bash -c "timeout 6 bash -c 'exec 3<>/dev/tcp/1.1.1.1/443' 2>&1; echo exit=\$?" | tr '\n' ' '; echo
      printf '%s: resolver file of the machine and of the proxy container -> ' "$m"
      { docker exec "$(ctr $m)" grep -h nameserver /etc/resolv.conf; } | tr '\n' ' '; echo
      printf '%s: namespaces of the ingress process, curl https://acme-v02.api.letsencrypt.org/directory -> ' "$m"
      docker exec "$(ctr $m)" bash -c 'p=$(systemctl show -p MainPID --value "$(systemctl list-units --plain --no-legend --state=running "nca-ingress@*" | awk "NR==1{print \$1}")"); [ "${p:-0}" -gt 0 ] || { echo no-ingress-process exit=0; exit; }; nsenter -t $p -n -m curl -sS -m 5 -o /dev/null https://acme-v02.api.letsencrypt.org/directory; echo exit=$?' 2>&1 | tr '\n' ' '; echo
    done
  } >"$OUT/egress-tests.txt" 2>&1
  {
    echo "# counters of the rule right after the tests above, before any deploy (pkts bytes target)"
    for m in m1 m2 m3; do echo "## $m"; docker exec "$(ctr $m)" iptables -vnxL NCA_BL_EGRESS | grep -i "REJECT"; done
  } >"$OUT/egress-counters-after-tests.txt" 2>&1
  cat "$OUT/egress-tests.txt" "$OUT/egress-counters-after-tests.txt"
  ;;
stop)
  sleep 2
  sudo -n kill -INT "$(cat /tmp/cor080-tcpdump.pid)" 2>/dev/null; sleep 2
  {
    echo "# counters of the rule at the end of the run (pkts bytes target ...)"
    for m in m1 m2 m3; do echo "## $m"; docker exec "$(ctr $m)" iptables -vnxL NCA_BL_EGRESS; docker exec "$(ctr $m)" ip6tables -vnxL OUTPUT; done
  } >"$OUT/egress-counters.txt" 2>&1
  for m in m1 m2; do
    docker exec "$(ctr $m)" journalctl -u 'nca-ingress*' -u nca --no-pager -o cat >"$OUT/caddy-$m.log" 2>&1
  done
  sudo -n chown "$(id -u):$(id -g)" /tmp/cor080-bridge.pcap /tmp/cor080-tcpdump.log 2>/dev/null
  cp /tmp/cor080-tcpdump.log "$OUT/tcpdump.log"
  tcpdump -nn -tt -q -r /tmp/cor080-bridge.pcap >"$OUT/bridge-capture.txt" 2>&1
  python3 "$(dirname "${BASH_SOURCE[0]}")/egress_report.py" "$OUT/bridge-capture.txt" "$SUB" >"$OUT/egress-report.txt" 2>&1
  {
    echo "# connections opened (SYN without ACK) by an address of the cluster subnet towards the gateway $SUB.1, the only way out of the bridge"
    tcpdump -nn -r /tmp/cor080-bridge.pcap "src net $SUB.0/24 and dst host $SUB.1 and tcp[tcpflags] & tcp-syn != 0 and tcp[tcpflags] & tcp-ack == 0" 2>/dev/null | wc -l
    echo "# UDP packets that are not WireGuard (51820) between machines: first 20"
    tcpdump -nn -r /tmp/cor080-bridge.pcap "udp and not port 51820" 2>/dev/null | head -20
    echo "# the same, count"
    tcpdump -nn -r /tmp/cor080-bridge.pcap "udp and not port 51820" 2>/dev/null | wc -l
    echo "# ICMP packets: count"
    tcpdump -nn -r /tmp/cor080-bridge.pcap "icmp" 2>/dev/null | wc -l
  } >>"$OUT/egress-report.txt" 2>&1
  {
    for m in m1 m2; do
      echo "## $m: proxy log lines that name a certificate authority or an address it dialled"
      echo "lines naming acme-v02.api.letsencrypt.org or acme.zerossl.com: $(zcat -f "$OUT/caddy-$m.log" | grep -c 'acme-v02.api.letsencrypt.org\|acme.zerossl.com')"
      echo "of them, a name lookup refused at 127.0.0.77:53: $(zcat -f "$OUT/caddy-$m.log" | grep -c 'lookup [a-z0-9.-]* on 127.0.0.77:53')"
      echo "log lines with 'dial tcp <ip>' (a connection to an address): $(zcat -f "$OUT/caddy-$m.log" | grep -c 'dial tcp [0-9]')"
      echo "log lines 'certificate obtained successfully' by issuer: $(zcat -f "$OUT/caddy-$m.log" | grep 'certificate obtained successfully' | grep -o '"identifier":"[^"]*","issuer":"[^"]*"' | sort | uniq -c | tr '\n' ';')"
    done
  } >"$OUT/caddy-acme-attempts.txt" 2>&1
  cat "$OUT/caddy-acme-attempts.txt" >>"$OUT/egress-report.txt"
  cat "$OUT/egress-report.txt"
  gzip -9 -f "$OUT/bridge-capture.txt"; gzip -9 -c /tmp/cor080-bridge.pcap >"$OUT/bridge.pcap.gz"
  for f in "$OUT"/caddy-*.log; do gzip -9 -f "$f"; done
  sudo -n rm -f /tmp/cor080-bridge.pcap /tmp/cor080-tcpdump.log /tmp/cor080-tcpdump.pid
  ;;
esac
