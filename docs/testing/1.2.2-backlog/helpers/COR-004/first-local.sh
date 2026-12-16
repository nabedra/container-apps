#!/usr/bin/env bash
# First-attempt fixture run: bare systemd machines (containers) P-m2 (wg hidden), P-m3 (Docker stopped),
# P-m4 (Docker API reported as 1.24). `nca init` stdout carries the admin key: it is never kept.
P=${P:-nca-bl-cor004}
H=$(cd "$(dirname "$0")" && pwd)
x() { local m=$1; shift; timeout 120 docker exec "$P-$m" "$@"; }
sh_() { local m=$1; shift; timeout 120 docker exec "$P-$m" bash -c "$*"; }
snap() {
  local m=$1
  echo "-- state of $m"
  sh_ $m 'nca status --json 2>&1 | tr -d "\n" | head -c 600; echo; echo "status exit ${PIPESTATUS[0]}"'
  sh_ $m 'echo "/var/lib/nca: $(ls /var/lib/nca 2>&1 | tr "\n" " ")"; echo "nca unit: $(systemctl is-active nca 2>&1)"; echo "docker containers: $(docker ps -a --format "{{.Names}}" 2>&1 | tr "\n" " ")"; echo "docker networks: $(docker network ls --format "{{.Name}}" 2>&1| tr "\n" " ")"; echo "links: $(ip -br link | cut -d" " -f1 | tr "\n" " ")"; echo "nft tables: $(nft list tables 2>&1 | tr "\n" ";")"'
}
run() { # run MACHINE LABEL CMD...  (stdout discarded for init/join, stderr kept)
  local m=$1 l=$2; shift 2
  local t0=$(date +%s.%N)
  timeout 120 docker exec "$P-$m" "$@" >/dev/null 2>/tmp/cor004.err
  local rc=$?
  echo "$m $l: exit $rc after $(echo "$(date +%s.%N) - $t0" | bc | cut -c1-5) s"
  sed 's/^/    stderr: /' /tmp/cor004.err | head -8
}
journal() { sh_ $1 'echo "journal warnings: $(journalctl -u nca --no-pager 2>/dev/null | grep -c -i "warn")"; journalctl -u nca --no-pager 2>/dev/null | grep -i "warn" | sed "s/^.*nca\[[0-9]*\]: //" | cut -c1-230 | sort | uniq -c | sort -rn | head -6'; }

echo "### load $(cut -d" " -f1-3 /proc/loadavg)"
echo "##### CASE wg: P-m2 with /usr/bin/wg moved away"
x m2 mv /usr/bin/wg /usr/bin/wg.hidden
x m2 sh -c 'command -v wg || echo "wg: not found"'
run m2 "nca install" nca install
run m2 "nca init" nca init --name cor004wg --advertise 172.31.242.12:7400
sleep 25
snap m2
journal m2
sh_ m2 'nca machines 2>&1 | head -4; echo "machines exit ${PIPESTATUS[0]}"'

echo; echo "##### CASE docker stopped: P-m3"
x m3 systemctl stop docker.service docker.socket
x m3 systemctl is-active docker.service
run m3 "nca install (Docker stopped)" nca install
snap m3
echo "(supply Docker, install, stop Docker again)"
x m3 systemctl start docker.service
sleep 5
run m3 "nca install (Docker up)" nca install
sleep 3
x m3 systemctl stop docker.service docker.socket
run m3 "nca init (Docker stopped)" nca init --name cor004dk --advertise 172.31.242.13:7400
sleep 15
snap m3
journal m3
x m3 systemctl start docker.service
sleep 8
run m3 "nca init again (Docker up)" nca init --name cor004dk --advertise 172.31.242.13:7400
sleep 10
snap m3

echo; echo "##### CASE API 1.24: P-m4 behind a proxy"
x m4 mkdir -p /opt/cor004
docker cp $H/apiproxy.pl $P-m4:/opt/cor004/apiproxy.pl
x m4 systemd-run --unit=apiproxy perl /opt/cor004/apiproxy.pl /run/apiproxy.sock /var/run/docker.sock
sleep 2
sh_ m4 'curl -s --unix-socket /run/apiproxy.sock -i http://d/_ping | grep -i api-version; curl -s --unix-socket /run/apiproxy.sock http://d/version | grep -o "\"ApiVersion\":\"[0-9.]*\""; echo "direct: $(curl -s --unix-socket /var/run/docker.sock -i http://d/_ping | grep -i api-version)"'
sh_ m4 'mkdir -p /etc/nca && echo "{\"docker_socket\":\"/run/apiproxy.sock\"}" > /etc/nca/config.json'
run m4 "nca install (API 1.24)" nca install
run m4 "nca init (API 1.24)" nca init --name cor004api --advertise 172.31.242.14:7400
sleep 15
snap m4
journal m4
echo "### load $(cut -d" " -f1-3 /proc/loadavg)"
