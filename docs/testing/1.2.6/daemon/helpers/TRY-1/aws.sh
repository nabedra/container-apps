#!/usr/bin/env bash
# A trial for the builder of 1.2.6, not a record: a new cluster without Caddy, on two real machines.
# minutes: 25
# machines: 2
# judged: no
set -uo pipefail
mkdir -p "$RECORD_OUT"
export PYTHONPATH=$PWD/sdk/python/src PYTHONDONTWRITEBYTECODE=1
read -r IP1 IP2 <<<"$(echo $NCA_MACHINES)"
on() { local m=$1; shift; if [ "$m" = m1 ]; then sudo bash -c "$*"; else ssh "$m" "sudo bash -c $(printf %q "$*")"; fi; }
say() { printf '\n== %s %s\n' "$(date +%T)" "$*"; }
look() { for m in "$@"; do say "$m"; on "$m" 'docker ps -a --format "{{.Names}} {{.Image}} {{.Status}}"; docker images --format "{{.Repository}}:{{.Tag}}"; systemctl list-units --all --no-legend --plain "nca*"; ss -Hltnp "( sport = :80 or sport = :443 )"; cat /var/lib/nca/ingress.json 2>/dev/null; echo; ls /usr/local/libexec/nca /var/lib/nca* -d /run/nca* /etc/systemd/system/nca* 2>/dev/null'; done; }
gave() { # URL-HOST IP
    for ip in $IP1 $IP2; do
        printf 'http  %s ' $ip; curl -sS -m 5 -o /dev/null -w '%{http_code} %{time_total}\n' -H 'Host: plain.test' http://$ip/ 2>&1
        printf 'https %s ' $ip; curl -sSk -m 5 -o /dev/null -w '%{http_code} h%{http_version} %{time_total}\n' --resolve own.test:443:$ip https://own.test/ 2>&1
        printf 'cert  %s ' $ip; echo | timeout 5 openssl s_client -connect $ip:443 -servername own.test 2>/dev/null | openssl x509 -noout -subject -issuer -enddate 2>&1 | tr '\n' ' '; echo
    done
}
{
sudo install -m 755 "$NCA_BIN" /usr/local/bin/nca
scp -q "$NCA_BIN" m2:/tmp/nca && ssh m2 'sudo mkdir -p -m 700 /root/bin && sudo install -m 700 /tmp/nca /root/bin/nca && sudo ln -s /root/bin/nca /usr/local/bin/nca'
say setup
time sudo nca --json setup --name try --advertise "$IP1:7400" </dev/null >"$HOME/setup.json"
python3 -c 'import json,sys,os; d=json.load(open(sys.argv[1])); os.umask(0o77); open(sys.argv[2],"w").write(d["api_key"]); print(sorted(d))' "$HOME/setup.json" "$HOME/key"
rm -f "$HOME/setup.json"
say join
sudo nca --json machine invite --role worker | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])' |
    ssh m2 "sudo nca --json join --peer $IP1:7400 --token-stdin --ingress --advertise $IP2:7400"
look m1 m2
say deploy
cat >"$HOME/deploy.py" <<'PY'
import sys
from nabedra_container_apps import App, Cluster, Route
with Cluster(f"https://{sys.argv[1]}:7400", api_key=open(sys.argv[2]).read().strip(), timeout="30s") as c:
    app = App("web", image="busybox:stable", port=8080, scale=2, command=["sh", "-c", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              routes=[Route("plain.test", https=False), Route("own.test", https="internal")], stop_timeout="1s")
    print(c.deploy(app).wait_ready(timeout="120s").state)
PY
time python3 "$HOME/deploy.py" "$IP1" "$HOME/key"
for n in 1 2 3; do sleep 5; gave; done
say "what each machine says of its ingress"
sudo nca --json machines | python3 -c 'import json,sys; [print(m["id"]) for m in json.load(sys.stdin)["items"]]' | while read -r id; do sudo nca --json machine get "$id" | python3 -c 'import json,sys; m=json.load(sys.stdin); print(m["id"], m.get("ingress"), m.get("ingress_note"), m.get("state"))'; done
look m1 m2
say "a daemon that restarts, and one that is killed"
on m1 'systemctl restart nca'; gave; on m2 'systemctl kill -s KILL nca'; gave; sleep 5; gave
say "the ingress process is killed"
on m1 'systemctl kill -s KILL "nca-ingress@*"'; gave; sleep 3; gave; look m1
say "the cloud's credentials, from the ingress's unit and from outside it"
on m1 'n=$(systemctl list-units --no-legend --plain "nca-ingress@*" | cut -d" " -f1); systemctl show $n -p IPAddressDeny -p MemoryMax -p WatchdogUSec; g=/sys/fs/cgroup$(systemctl show $n -p ControlGroup --value); ask() { curl -sS -m 3 -o /dev/null -w "%{http_code}\n" -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" http://169.254.169.254/latest/api/token 2>&1; }; echo "outside: $(ask)"; echo "inside: $(echo $BASHPID >$g/cgroup.procs; ask)"'
say "what the denied addresses cost: 30 s of the same load, with and without"
tools=$(mktemp -d); curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"; GO111MODULE=off CGO_ENABLED=0 "$tools/go/bin/go" build -o "$tools/toy" "$PWD/docs/testing/1.2.6/daemon/helpers/TRY-2/main.go"
scp -q "$tools/toy" m2:/tmp/toy
cat >"$HOME/fast.py" <<'PY'
import sys
from nabedra_container_apps import App, Cluster, Route
with Cluster(f"https://{sys.argv[1]}:7400", api_key=open(sys.argv[2]).read().strip(), timeout="30s") as c:
    app = App("fast", image="nginx:stable-alpine", port=80, scale=2, routes=[Route("fast.test", https=False), Route("fastest.test", https="internal")])
    print(c.deploy(app).wait_ready(timeout="120s").state)
PY
python3 "$HOME/fast.py" "$IP1" "$HOME/key"; sleep 3
busy() { awk '/^cpu /{print $2+$3+$4+$7+$8}' /proc/stat; }
for round in 1 2 3; do for deny in with without; do
    [ $deny = with ] && d="169.254.169.254 fd00:ec2::254" || d=
    on m1 "n=\$(systemctl list-units --no-legend --plain 'nca-ingress@*' | cut -d' ' -f1); systemctl set-property --runtime \$n IPAddressDeny= ; [ -z '$d' ] || systemctl set-property --runtime \$n IPAddressDeny='$d'"
    sleep 1; b=$(busy); ssh m2 "HTTP_HOST=fast.test HTTPS_HOST=fastest.test /tmp/toy load 30 1000 200 $IP1 $IP1" | grep -v '^second' >"$RECORD_OUT/cost-$round-$deny.txt"; echo "$round $deny: $(($(busy) - b)) ticks; $(grep -c FAILED "$RECORD_OUT/cost-$round-$deny.txt") failed"; grep -h FAILED "$RECORD_OUT/cost-$round-$deny.txt" | head -3
done; done
say "m2 starts anew without its daemon"
on m2 'ls -la /usr/local/libexec/nca; systemctl is-enabled nca-ingress.service nca-ingress-80.socket nca-ingress-443.socket; systemctl disable nca 2>&1; (sleep 1; reboot) >/dev/null 2>&1 &'
sleep 15; for i in $(seq 90); do curl -sS -m 1 -o /dev/null -H 'Host: none.test' http://$IP2/ 2>/dev/null && break; sleep 1; done; say "it answers after about $((15 + i)) s"
curl -sS -m 3 -w ' %{http_code}\n' -H 'Host: none.test' http://$IP2/
for i in $(seq 60); do ssh -o ConnectTimeout=2 m2 true 2>/dev/null && break; sleep 1; done
on m2 'systemctl is-active nca nca-ingress; systemctl enable --now nca 2>&1'; sleep 15; gave
say "m2 is uninstalled, without and with --purge"
on m2 'nca uninstall --yes || nca uninstall'; look m2; on m2 'nca uninstall --purge --yes || nca uninstall --purge'; look m2
say "m1 purged"
on m1 'nca uninstall --purge --yes || nca uninstall --purge'; look m1
on m1 'cat /etc/passwd | grep nca; ls -la /var/lib/private 2>/dev/null; ip -br link'
} 2>&1 | tee "$RECORD_OUT/try.txt"
for m in m1 m2; do on $m 'journalctl -o short-precise --no-pager -u "nca*"' >"$RECORD_OUT/$m.journal.txt" 2>&1; done
rm -f "$HOME/key"
exit 0
