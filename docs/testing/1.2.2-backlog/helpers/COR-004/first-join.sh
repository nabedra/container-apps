#!/usr/bin/env bash
# First-attempt join run on fresh machines: P-m1 is the cluster, P-m2 has wg hidden, P-m3 has Docker stopped,
# P-m4 sees Docker API 1.24. The invite token goes from one docker exec to the next through a pipe, never to a file.
P=${P:-nca-bl-cor004}
H=$(cd "$(dirname "$0")" && pwd)
x() { local m=$1; shift; timeout 120 docker exec "$P-$m" "$@"; }
sh_() { local m=$1; shift; timeout 120 docker exec "$P-$m" bash -c "$*"; }
joinrun() { # joinrun MACHINE LABEL
  local m=$1 l=$2 t0 rc
  t0=$(date +%s.%N)
  docker exec "$P-m1" nca --json machine invite --role worker 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])' |
    timeout 120 docker exec -i "$P-$m" nca join --peer 172.31.242.11:7400 --token-stdin --advertise "172.31.242.1${m#m}:7400" >/dev/null 2>/tmp/cor004.err
  rc=${PIPESTATUS[1]}
  echo "$m $l: exit $rc after $(echo "$(date +%s.%N) - $t0" | bc | cut -c1-5) s"
  sed 's/^/    stderr: /' /tmp/cor004.err | head -8
}
machines() { echo "machines on m1: $(docker exec $P-m1 nca --json machines 2>&1 | python3 -c 'import json,sys; d=json.load(sys.stdin); print([(m["id"][-2:],m["state"]) for m in d["items"]])')"; }
state() { local m=$1; echo "-- $m"; docker exec $P-$m nca status --json 2>&1 | python3 -c 'import json,sys; d=json.load(sys.stdin); print({k: d["local"].get(k) for k in ["initialised","cluster_id","machine"]})'; sh_ $m 'echo "unit $(systemctl is-active nca); links: $(ip -br link | cut -d" " -f1 | tr "\n" " ")"; echo "docker: $(docker ps -a --format "{{.Names}}" 2>&1| tr "\n" " ")"'; }
echo "### load $(cut -d" " -f1-3 /proc/loadavg)"
x m1 nca install; x m1 nca init --name cor004j --advertise 172.31.242.11:7400 >/dev/null 2>&1; echo "m1 init exit $?"
sleep 10; machines
for m in m2 m3 m4; do x $m nca install >/dev/null 2>&1; echo "$m install exit $?"; done
echo "##### join with wg hidden (m2)"
x m2 mv /usr/bin/wg /usr/bin/wg.hidden
joinrun m2 "nca join (wg missing)"
sleep 20; machines; state m2
echo "##### join with Docker stopped (m3)"
x m3 systemctl stop docker.service docker.socket
joinrun m3 "nca join (Docker stopped)"
sleep 15; machines; state m3
echo "##### join with API 1.24 (m4)"
x m4 mkdir -p /opt/cor004
docker cp $H/apiproxy.pl $P-m4:/opt/cor004/apiproxy.pl
x m4 systemd-run --unit=apiproxy perl /opt/cor004/apiproxy.pl /run/apiproxy.sock /var/run/docker.sock >/dev/null 2>&1
sleep 2
sh_ m4 'echo "{\"docker_socket\":\"/run/apiproxy.sock\"}" > /etc/nca/config.json; systemctl restart nca'
sleep 5
joinrun m4 "nca join (API 1.24)"
sleep 20; machines; state m4
echo "### load $(cut -d" " -f1-3 /proc/loadavg)"
