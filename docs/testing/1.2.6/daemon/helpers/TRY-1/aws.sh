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
look() { for m in "$@"; do say "$m"; on "$m" 'docker ps -a --format "{{.Names}} {{.Image}} {{.Status}}"; docker images --format "{{.Repository}}:{{.Tag}}"; systemctl list-units --all --no-legend --plain "nca*"; ss -Hltnp "( sport = :80 or sport = :443 )"; cat /var/lib/nca/ingress.json 2>/dev/null; echo; ls /var/lib/nca* -d /run/nca* /etc/systemd/system/nca* 2>/dev/null'; done; }
gave() { # URL-HOST IP
    for ip in $IP1 $IP2; do
        printf 'http  %s ' $ip; curl -sS -m 5 -o /dev/null -w '%{http_code} %{time_total}\n' -H 'Host: plain.test' http://$ip/ 2>&1
        printf 'https %s ' $ip; curl -sSk -m 5 -o /dev/null -w '%{http_code} h%{http_version} %{time_total}\n' --resolve own.test:443:$ip https://own.test/ 2>&1
        printf 'cert  %s ' $ip; echo | timeout 5 openssl s_client -connect $ip:443 -servername own.test 2>/dev/null | openssl x509 -noout -subject -issuer -enddate 2>&1 | tr '\n' ' '; echo
    done
}
{
sudo install -m 755 "$NCA_BIN" /usr/local/bin/nca
scp -q "$NCA_BIN" m2:/tmp/nca && ssh m2 'sudo install -m 755 /tmp/nca /usr/local/bin/nca'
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
say "m2 is uninstalled, without and with --purge"
on m2 'nca uninstall --yes || nca uninstall'; look m2; on m2 'nca uninstall --purge --yes || nca uninstall --purge'; look m2
say "m1 purged"
on m1 'nca uninstall --purge --yes || nca uninstall --purge'; look m1
on m1 'cat /etc/passwd | grep nca; ls -la /var/lib/private 2>/dev/null; ip -br link'
} 2>&1 | tee "$RECORD_OUT/try.txt"
for m in m1 m2; do on $m 'journalctl -o short-precise --no-pager -u "nca*"' >"$RECORD_OUT/$m.journal.txt" 2>&1; done
rm -f "$HOME/key"
exit 0
