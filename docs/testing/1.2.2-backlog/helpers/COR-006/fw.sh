#!/usr/bin/env bash
# COR-006: the firewall of the machine containers, the metadata sink and the logs.
#
#   fw.sh fixtures OUT     start the metadata sink (answers 404) and the webhook receiver (answers 200) as containers
#                          on the cluster subnet; one request of our own to each
#   fw.sh install          put the rules into every machine container (m1..m4) and a drop-in on nca.service
#   fw.sh capture start OUT | stop OUT     capture the NFLOG group of every machine's own network namespace
#   fw.sh counters OUT FILE                write the rule counters of every machine
#   fw.sh test OUT         positive tests of the logging (run once nca.service exists on m1)
#   fw.sh remove           take the fixtures away
#
# The rules sit in each machine container's own network namespace. The daemon, the proxy (host networking) and every
# other process of the machine send through OUTPUT; the pods' traffic is forwarded through FORWARD of the same
# namespace. Chain COR006_OUT (called first in OUTPUT) returns for loopback and for the allowed destinations: the four
# machines, the local registry, the client, the sink and the receiver (all on the cluster subnet), the overlay and pod
# range 100.64.0.0/10 and the inner Docker bridge 10.210.0.0/24. Everything else goes to COR006_CG, which sends the
# packet to a chain per source cgroup that NFLOGs it (group 11, prefix "COR006 DROP out cg=<name> ") and drops it. The
# cgroup of a service is a new one at each start, so the per-cgroup rules are rebuilt by cor006-cgrules, which runs in
# front of nca.service (ExecStartPre) and so before the daemon opens its first socket. FORWARD is the same with prefix
# "COR006 DROP fwd " (forwarded packets have no socket, so no cgroup). Link-local multicast (224.0.0.0/24, the kernel's IGMP reports) is let through. IPv6 other than loopback and the link-local scope (neighbour discovery, MLD) is logged and dropped.
# 169.254.169.254:80 is rewritten in nat/OUTPUT to the sink; the sink's address is on the allowed list.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.254}
SUB=$LIVE_SUBNET_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
MACHINES="m1 m2 m3 m4"
SINK_IP=$SUB.31
RECV_IP=$SUB.32
GROUP=11
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PYIMAGE=python:3.11-slim-bookworm
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
FIX=$WORK/fixtures

ALLOW="$SUB.11 $SUB.12 $SUB.13 $SUB.14 $SUB.29 $SUB.30 $SUB.31 $SUB.32 100.64.0.0/10 10.210.0.0/24"

cgrules_script() {
  cat <<'EOS'
#!/bin/sh
# COR006: rebuild the per-cgroup rules. Run before nca.service starts and after any change of a cgroup.
iptables -F COR006_CG
for u in nca docker containerd; do
  [ -d /sys/fs/cgroup/system.slice/$u.service ] && iptables -A COR006_CG -m cgroup --path system.slice/$u.service -j COR006_DROP_$u
done
iptables -A COR006_CG -j COR006_DROP_other
exit 0
EOS
}

install_one() {
  local m=$1 c; c=$(ctr "$m")
  cgrules_script | docker exec -i "$c" sh -c 'cat > /usr/local/sbin/cor006-cgrules; chmod 755 /usr/local/sbin/cor006-cgrules'
  docker exec -i "$c" sh -s <<EOF
set -e
for t in iptables ip6tables; do
  \$t -D OUTPUT -j COR006_OUT 2>/dev/null || true
  \$t -D FORWARD -j COR006_FWD 2>/dev/null || true
done
iptables -t nat -D OUTPUT -d 169.254.169.254 -p tcp --dport 80 -j DNAT --to-destination $SINK_IP:80 2>/dev/null || true
for ch in COR006_OUT COR006_CG COR006_FWD COR006_DROP_nca COR006_DROP_docker COR006_DROP_containerd COR006_DROP_other; do
  iptables -N \$ch 2>/dev/null || iptables -F \$ch
done
ip6tables -N COR006_OUT 2>/dev/null || ip6tables -F COR006_OUT
for u in nca docker containerd; do
  iptables -A COR006_DROP_\$u -j NFLOG --nflog-group $GROUP --nflog-prefix "COR006 DROP out cg=system.slice/\$u.service "
  iptables -A COR006_DROP_\$u -j DROP
done
iptables -A COR006_DROP_other -j NFLOG --nflog-group $GROUP --nflog-prefix "COR006 DROP out cg=other "
iptables -A COR006_DROP_other -j DROP
iptables -A COR006_OUT -o lo -j RETURN
iptables -A COR006_OUT -d 224.0.0.0/24 -j RETURN
for d in $ALLOW; do iptables -A COR006_OUT -d \$d -j RETURN; done
iptables -A COR006_OUT -j COR006_CG
for d in $ALLOW; do iptables -A COR006_FWD -d \$d -j RETURN; done
iptables -A COR006_FWD -j NFLOG --nflog-group $GROUP --nflog-prefix "COR006 DROP fwd "
iptables -A COR006_FWD -j DROP
ip6tables -A COR006_OUT -o lo -j RETURN
ip6tables -A COR006_OUT -d ff02::/16 -j RETURN
ip6tables -A COR006_OUT -d fe80::/10 -j RETURN
ip6tables -A COR006_OUT -j NFLOG --nflog-group $GROUP --nflog-prefix "COR006 DROP out6 "
ip6tables -A COR006_OUT -j DROP
/usr/local/sbin/cor006-cgrules
iptables -I OUTPUT 1 -j COR006_OUT
iptables -I FORWARD 1 -j COR006_FWD
ip6tables -I OUTPUT 1 -j COR006_OUT
iptables -t nat -I OUTPUT 1 -d 169.254.169.254 -p tcp --dport 80 -j DNAT --to-destination $SINK_IP:80
mkdir -p /etc/systemd/system/nca.service.d
printf '[Service]\nExecStartPre=/usr/local/sbin/cor006-cgrules\n' > /etc/systemd/system/nca.service.d/cor006.conf
systemctl daemon-reload
EOF
}

capture_pidfile() { printf '%s/cap-%s.pid' "$FIX" "$1"; }

case ${1:?mode} in
fixtures)
  OUT=$(realpath -m "${2:?out}"); mkdir -p "$OUT" "$FIX"
  docker rm -f "$(ctr sink)" "$(ctr recv)" >/dev/null 2>&1
  : >"$FIX/sink.jsonl"; : >"$FIX/recv.jsonl"; chmod 666 "$FIX/sink.jsonl" "$FIX/recv.jsonl"
  cp "$HERE/sink.py" "$FIX/sink.py"
  docker run -d --name "$(ctr sink)" --network "$LIVE_PREFIX-net" --ip "$SINK_IP" -v "$FIX:/fx" "$PYIMAGE" \
    python3 /fx/sink.py /fx/sink.jsonl 404 80 >/dev/null || exit 1
  # the receiver speaks TLS (webhook URLs are https:// only); its leaf is issued by a throwaway CA that the system store of
  # every machine trusts (the daemon reads the system roots for webhook deliveries)
  P=$WORK/pki; rm -rf "$P"; mkdir -p "$P"
  ( cd "$P" && openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=cor006-test-ca \
      -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
    printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$RECV_IP" >ext &&
    openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=cor006-receiver >/dev/null 2>&1 &&
    openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1 ) || exit 1
  cp "$P/srv.crt" "$P/srv.key" "$FIX/"; chmod 644 "$FIX/srv.key"
  for m in $MACHINES; do
    docker cp "$P/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/cor006-test-ca.crt" &&
    docker exec "$(ctr "$m")" update-ca-certificates >/dev/null 2>&1 || exit 1
  done
  docker run -d --name "$(ctr recv)" --network "$LIVE_PREFIX-net" --ip "$RECV_IP" -v "$FIX:/fx" "$PYIMAGE" \
    python3 /fx/sink.py /fx/recv.jsonl 200 8443 /fx/srv.crt /fx/srv.key >/dev/null || exit 1
  sleep 3
  # one request of our own to each, from the host (the sink and receiver log them; the analysis lists them apart)
  echo "own request to the sink:"; curl -s -m 5 -o /dev/null -w '%{http_code}\n' -H 'X-Cor006-Own-Check: host' "http://$SINK_IP/own-check-from-host"
  echo "own request to the receiver:"; curl -s -m 5 --cacert "$P/ca.crt" -o /dev/null -w '%{http_code}\n' -X POST -d own -H 'X-Cor006-Own-Check: host' "https://$RECV_IP:8443/own-check"
  ;;
install)
  for m in $MACHINES; do install_one "$m" || { echo "install on $m failed"; exit 1; }; done
  ;;
capture)
  OUT=$(realpath -m "${3:?out}"); mkdir -p "$OUT" "$FIX"
  case ${2:?start|stop} in
  start)
    for m in $MACHINES; do
      pid=$(docker inspect -f '{{.State.Pid}}' "$(ctr "$m")")
      sudo -n rm -f "/tmp/$LIVE_PREFIX-nflog-$m.pcap"
      sudo -n sh -c "nohup nsenter -t $pid -n tcpdump -i nflog:$GROUP -Z root -nn -U -w /tmp/$LIVE_PREFIX-nflog-$m.pcap >/tmp/$LIVE_PREFIX-nflog-$m.log 2>&1 & echo \$! >$(capture_pidfile $m)"
    done
    sleep 3
    for m in $MACHINES; do echo "$m: $(cat "/tmp/$LIVE_PREFIX-nflog-$m.log")"; done
    ;;
  stop)
    sleep 2
    for m in $MACHINES; do sudo -n pkill -INT -f "tcpdump -i nflog:$GROUP -Z root -nn -U -w /tmp/$LIVE_PREFIX-nflog-$m.pcap"; done
    sleep 2
    for m in $MACHINES; do
      sudo -n chown "$(id -u):$(id -g)" "/tmp/$LIVE_PREFIX-nflog-$m.pcap" "/tmp/$LIVE_PREFIX-nflog-$m.log" 2>/dev/null
      cp "/tmp/$LIVE_PREFIX-nflog-$m.pcap" "$OUT/nflog-$m.pcap"; cp "/tmp/$LIVE_PREFIX-nflog-$m.log" "$OUT/nflog-$m.tcpdump.log"
      sudo -n rm -f "/tmp/$LIVE_PREFIX-nflog-$m.pcap" "/tmp/$LIVE_PREFIX-nflog-$m.log"
    done
    python3 "$HERE/parse_nflog.py" $(for m in $MACHINES; do printf '%s %s ' "$m" "$OUT/nflog-$m.pcap"; done) | sort >"$OUT/drop-log.tsv"
    gzip -9 -f "$OUT"/nflog-*.pcap
    ;;
  esac
  ;;
counters)
  OUT=$(realpath -m "${2:?out}"); FILE=${3:?name}
  { for m in $MACHINES; do
      echo "## $m $(date -u +%FT%T.%3NZ)"
      for ch in COR006_OUT COR006_CG COR006_FWD COR006_DROP_nca COR006_DROP_docker COR006_DROP_containerd COR006_DROP_other; do
        docker exec "$(ctr "$m")" iptables -vnxL $ch
      done
      docker exec "$(ctr "$m")" ip6tables -vnxL COR006_OUT
      docker exec "$(ctr "$m")" iptables -t nat -vnxL OUTPUT | grep -i "169.254"
    done; } >"$OUT/$FILE" 2>&1
  ;;
test)
  # Positive tests of the logging on m1: a packet to 203.0.113.7:9999 (TEST-NET-3, never routed) from a process placed
  # in the cgroup of nca.service, from one placed in docker.service, from an ordinary process, and from a pod
  # (forwarded). A request to the local registry must pass and must not be logged.
  OUT=$(realpath -m "${2:?out}"); c=$(ctr m1)
  {
  echo "# positive tests on m1, $(date -u +%FT%T.%3NZ)"
  for cg in nca docker; do
    echo "## from a process inside system.slice/$cg.service: t=$(date -u +%FT%T.%3NZ)"
    docker exec "$c" sh -c "echo \$\$ > /sys/fs/cgroup/system.slice/$cg.service/cgroup.procs && cat /proc/self/cgroup && exec curl -sS -m 2 -o /dev/null http://203.0.113.7:9999/from-$cg-service; echo curl-exit=\$?" 2>&1
  done
  echo "## from an ordinary process (docker exec): t=$(date -u +%FT%T.%3NZ)"
  docker exec "$c" sh -c 'cat /proc/self/cgroup; curl -sS -m 2 -o /dev/null http://203.0.113.7:9999/from-ordinary; echo curl-exit=$?' 2>&1
  echo "## from a pod (forwarded through the machine): t=$(date -u +%FT%T.%3NZ)"
  docker exec "$c" sh -c "docker run --rm --pull never $SUB.29:5000/live/busybox:stable wget -T 2 -q -O /dev/null http://203.0.113.7:9999/from-pod; echo wget-exit=\$?" 2>&1
  echo "## allowed: the local registry, t=$(date -u +%FT%T.%3NZ)"
  docker exec "$c" sh -c "curl -sS -m 3 -o /dev/null -w 'http=%{http_code}\n' http://$SUB.29:5000/v2/" 2>&1
  echo "## allowed: the sink through 169.254.169.254, t=$(date -u +%FT%T.%3NZ)"
  docker exec "$c" sh -c "curl -sS -m 3 -o /dev/null -w 'http=%{http_code}\n' -H 'X-Cor006-Own-Check: m1' http://169.254.169.254/own-check-from-m1" 2>&1
  } >"$OUT/firewall-tests.txt" 2>&1
  cat "$OUT/firewall-tests.txt"
  ;;
remove)
  docker rm -f "$(ctr sink)" "$(ctr recv)" >/dev/null 2>&1
  ;;
esac
