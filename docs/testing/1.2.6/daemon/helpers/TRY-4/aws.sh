#!/usr/bin/env bash
# A trial for the builder of 1.2.6, not a record: is a process that is only busy taken for one that hangs? A flood
# of new TLS connections on a machine with two CPUs. The patch writes how long each question took, and asks with
# every look instead of every fifth.
# minutes: 30
# machines: 2
# build: p docs/testing/1.2.6/daemon/helpers/TRY-4/asked.patch
# judged: no
set -uo pipefail
mkdir -p "$RECORD_OUT"; here=$PWD/docs/testing/1.2.6/daemon/helpers/TRY-4
export PYTHONPATH=$PWD/sdk/python/src PYTHONDONTWRITEBYTECODE=1
read -r IP1 IP2 <<<"$(echo $NCA_MACHINES)"
say() { printf '\n== %s %s\n' "$(date +%T)" "$*"; }
{
for n in $(seq 2 $(($(nproc --all) - 1))); do echo 0 | sudo tee /sys/devices/system/cpu/cpu$n/online >/dev/null; done; echo "m1 has $(nproc) CPUs"
tools=$(mktemp -d); curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
GO111MODULE=off CGO_ENABLED=0 "$tools/go/bin/go" build -o "$tools/flood" "$here/flood.go" && scp -q "$tools/flood" m2:/tmp/flood || exit 1
sudo install -m 755 "$NCA_BIN_p" /usr/local/bin/nca
sudo nca --json setup --name try --advertise "$IP1:7400" </dev/null >"$HOME/setup.json"
python3 -c 'import json,sys,os; d=json.load(open(sys.argv[1])); os.umask(0o77); open(sys.argv[2],"w").write(d["api_key"])' "$HOME/setup.json" "$HOME/key"; rm -f "$HOME/setup.json"
cat >"$HOME/deploy.py" <<'PY'
import sys
from nabedra_container_apps import App, Cluster, Route
with Cluster(f"https://{sys.argv[1]}:7400", api_key=open(sys.argv[2]).read().strip(), timeout="30s") as c:
    print(c.deploy(App("web", image="nginx:stable-alpine", port=80, routes=[Route("own.test", https="internal")])).wait_ready(timeout="120s").state)
PY
python3 "$HOME/deploy.py" "$IP1" "$HOME/key"; sleep 5
curl -sSk -o /dev/null -w '%{http_code}\n' --resolve own.test:443:$IP1 https://own.test/
unit=$(systemctl list-units --no-legend --plain 'nca-ingress@*' | cut -d' ' -f1)
idle() { awk '/^cpu[0-9]/{i+=$5+$6; t+=$2+$3+$4+$5+$6+$7+$8+$9} END {print i, t}' /proc/stat; }; other() { ssh m2 cat /proc/stat | awk '/^cpu /{print $5+$6, $2+$3+$4+$5+$6+$7+$8+$9}'; }
asked() { sudo journalctl -u nca -o cat --no-pager --since "$1" | grep 'asked the ingress' | sed 's/\x1b\[[0-9;]*m//g' | sed -E 's/.*ms=([0-9]+).*answered=([a-z]+).*/\1 \2/' | sort -n | awk '{a[NR]=$1; if ($2!="true") bad++} END {print NR, "questions,", bad+0, "without an answer; median", a[int((NR+1)/2)], "ms, 99 %", a[int(NR*0.99+0.5)], "ms, the slowest", a[NR], "ms"}'; }
for at in 20000 one 20000 20000 40000; do
    [ $at != one ] || { echo 0 | sudo tee /sys/devices/system/cpu/cpu1/online >/dev/null; say "from here on m1 has $(nproc) CPU"; continue; }
    say "$at at once"; since=$(date '+%F %T'); read -r i1 t1 <<<"$(idle)"; read -r o1 p1 <<<"$(other)"
    ssh m2 "sudo bash -c 'ulimit -n 200000; sysctl -qw net.ipv4.ip_local_port_range=\"1024 65535\"; /tmp/flood 75 $at $IP1:443 own.test'"
    read -r i2 t2 <<<"$(idle)"; read -r o2 p2 <<<"$(other)"; echo "CPUs of the client idle: $((100 * (o2 - o1) / (p2 - p1))) %"; echo "CPUs of m1 idle: $((100 * (i2 - i1) / (t2 - t1))) %"; asked "$since"
    systemctl show "$unit" -p NRestarts -p MemoryPeak | tr '\n' ' '; echo
    sleep 10
done
say "a process that hangs"; sudo pkill -STOP -f "[n]ca ingress --number"; b=$(date +%s); sleep 2; until curl -sSk -m 1 -o /dev/null --resolve own.test:443:$IP1 https://own.test/ 2>/dev/null; do sleep 0.2; done; echo "answers again after $(($(date +%s) - b)) s"
say "the whole time"
echo "lines 'the ingress does not answer': $(sudo journalctl -u nca -o cat --no-pager | grep -c 'the ingress does not answer; it is started again')"
echo "lines 'does not answer itself': $(sudo journalctl -u 'nca-ingress*' -o cat --no-pager | grep -c 'does not answer itself')"
curl -sSk -o /dev/null -w '%{http_code}\n' --resolve own.test:443:$IP1 https://own.test/
} 2>&1 | tee "$RECORD_OUT/try.txt"
sudo journalctl -o short-precise --no-pager -u 'nca*' >"$RECORD_OUT/m1.journal.txt"
exit 0
