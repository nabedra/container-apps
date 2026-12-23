#!/usr/bin/env bash
# Runs on the GitHub runner itself, as root: the state before `nca setup`, `sudo nca setup`, and the
# items of COR-001. It records; it decides nothing. The raw output of `nca setup` (it holds the admin
# key) stays in /root/setup.out (0600) on the runner and is printed with the key replaced.
# Copy of ../inhost.sh; the differences are listed in EXPECTED.md of this directory.
# Usage (run.sh): sudo -H bash inhost.sh RUNNER_USER
set -u
umask 077
runner_user=${1:?the user that types sudo nca setup}
cd /root
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
now() { cut -d' ' -f1 /proc/uptime; }
since() { awk -v a="$(now)" -v b="$T0" 'BEGIN { printf "%.2f", a - b }'; }

echo "== host $(hostname): $(. /etc/os-release; echo "$PRETTY_NAME"), kernel $(uname -r), uid $(id -u)"
echo "systemd: $(systemctl --version | head -1); PID 1: $(cat /proc/1/comm)"
echo "docker server: $(docker version --format '{{.Server.Version}} (API {{.Server.APIVersion}})')"
ls -l /var/run/docker.sock
echo "binary: $(sha256sum /usr/local/bin/nca)"
echo "version: $(nca version 2>&1)"
echo "ldd:"; ldd /usr/local/bin/nca | sed 's/ (0x[0-9a-f]*)//'
for p in docker.io containerd runc iptables nftables iproute2 kmod procps wireguard-tools tcpdump sqlite3 curl openssl python3-minimal; do
    echo "package $p: $(dpkg-query -W -f='${Status}; priority ${Priority}' "$p" 2>/dev/null || echo 'not installed')"
done
echo "docker.io depends: $(dpkg-query -W -f='${Depends}' docker.io 2>/dev/null)"
for c in systemctl docker nft ip iptables modprobe wg wg-quick python3 perl sqlite3 curl sudo; do
    echo "program $c: $(command -v "$c" || echo absent)"
done

echo "== precondition"
units=$(systemctl list-unit-files nca.service --no-legend)
echo "systemctl list-unit-files nca.service: '$units' ($(printf '%s' "$units" | wc -c) bytes)"
for p in /var/lib/nca /etc/nca /run/nca /etc/systemd/system/nca.service; do
    [ -e "$p" ] && echo "$p: EXISTS" || echo "$p: does not exist"
done
echo "nca processes: $(pgrep -x nca | wc -l)"
echo "containers: $(docker ps -a --format '{{.Names}}' | tr '\n' ' ')"
echo "docker networks: $(docker network ls --format '{{.Name}}' | sort | tr '\n' ' ')"
echo "nft tables: $(nft list tables | tr '\n' ';')"
echo "links: $(ip -o link show | awk -F': ' '{print $2}' | tr '\n' ' ')"

echo "== cluster commands before setup (exit status, first line of stderr)"
openssl req -x509 -newkey rsa:2048 -nodes -keyout k.pem -out c.pem -days 1 -subj /CN=cor001.test >/dev/null 2>&1
echo '{"resources":[]}' >d.json
one() { # words...
    local rc=0
    echo v | timeout 20 nca "$@" >cmd.out 2>cmd.err || rc=$?
    printf 'CMD exit %s: nca %s | %s | stdout %s bytes\n' "$rc" "$*" "$(head -1 cmd.err | redact)" "$(wc -c <cmd.out)"
}
id=0000000000000001
one machines
rc=0; sudo -u "$runner_user" -- nca machines >cmd.out 2>cmd.err </dev/null || rc=$?
printf 'CMD exit %s: nca machines (as %s, no sudo) | %s | stdout %s bytes\n' "$rc" "$runner_user" "$(head -1 cmd.err | redact)" "$(wc -c <cmd.out)"
one cluster status
one cluster resources
one cluster backup --out /root/backup.db
one cluster restore-authority --out /root/authority
one events
one local-webhook create --name w --url http://127.0.0.1:9/ --events app.deployed
one local-webhook list
one local-webhook update w --url http://127.0.0.1:9/x
one local-webhook delete w
one local-webhook test w
one local-webhook deliveries w
one webhook list
one webhook get w
one webhook remove w
one webhook test w
one webhook deliveries w
one machine get $id
one machine label $id a=b
one machine drain $id
one machine remove $id
one machine invite
one machine leave
one apps
one app get web
one app status web
one app pods web
one app logs web
one app start web
one app stop web
one app restart web
one app remove web
one app history web
one app rollback web 1
one app sources web
one app set-max-runtime web none
one quota set team=a --pods 1
one quota get team=a
one quota remove team=a
one quotas
one deploy -f /root/d.json
one jobs
one job get j
one job remove j
one job pause j
one job resume j
one job trigger j
one job runs
one job run get r
one job run cancel r
one job run logs r
one token create --scope read
one token list
one token revoke tok
one link list
one link remove link_000000000000
one secret set x --value-stdin
one secret list
one secret get x
one secret remove x
one cert add /root/c.pem /root/k.pem
one cert list
one cert get c
one cert remove c
one volumes
one volume get v
one volume remove v
one machine-scale get
one machine-scale remove
one usage status
one usage test
one update
one update status
echo "-- apart: commands of this machine"
one status
one start
one stop
one restart
rm -f k.pem c.pem d.json cmd.out cmd.err
echo "after those commands: unit $([ -e /etc/systemd/system/nca.service ] && echo present || echo absent), nca processes $(pgrep -x nca | wc -l), /var/lib/nca $([ -e /var/lib/nca ] && echo present || echo absent), /etc/nca $([ -e /etc/nca ] && echo present || echo absent)"

echo "== nca setup"
echo "uptime before: $(uptime)"
T0=$(now)
rc=0
timeout 180 sudo -u "$runner_user" -- sudo nca setup </dev/null >setup.out 2>&1 || rc=$?
echo "COMMAND: sudo nca setup (typed by $runner_user) -> exit $rc after $(since) s"
echo "-- output (key replaced)"
redact <setup.out
echo "-- end of output"

own=$(ip -4 -o addr show dev eth0 | awk '{print $4}' | cut -d/ -f1)
echo "own address: $own; default route: $(ip route show default)"

within() { # label, function that prints what it read and returns 0 when true
    local label=$1 f=$2 at shown ok=1
    while :; do
        at=$(since)
        if shown=$($f 2>&1); then ok=0; fi
        [ "$ok" = 0 ] && break
        awk -v a="$(since)" 'BEGIN { exit !(a < 29) }' || break
        sleep 1
    done
    echo "ITEM $label: $([ $ok = 0 ] && echo TRUE || echo FALSE) (read at T0+$at s): $(printf '%s' "$shown" | redact)"
}
active() { local v; v=$(systemctl is-active nca); echo "is-active printed '$v'"; [ "$v" = active ]; }
enabled() { local v; v=$(systemctl is-enabled nca 2>&1); echo "is-enabled printed '$v'"; [ "$v" = enabled ]; }
restart_always() {
    local f; f=$(systemctl show -p FragmentPath --value nca)
    echo "unit file '$f', lines 'Restart=always': $(grep -cx 'Restart=always' "${f:-/nonexistent}" 2>/dev/null)"
    [ "$f" = /etc/systemd/system/nca.service ] && grep -qx 'Restart=always' "$f"
}
p_config() { stat -c '%F, mode %a, %s bytes' /etc/nca/config.json && [ -f /etc/nca/config.json ]; }
p_data() { stat -c '%F, mode %a' /var/lib/nca && [ -d /var/lib/nca ]; }
p_run() { stat -c '%F, mode %a' /run/nca && [ -d /run/nca ]; }
p_sock() { stat -c '%F, mode %a' /run/nca/nca.sock && [ -S /run/nca/nca.sock ]; }
status_json() {
    local rc=0 flat
    nca status --json >status.json 2>status.err || rc=$?
    flat=$(tr -d ' \n' <status.json)
    echo "exit $rc $(head -1 status.err)"
    [ $rc = 0 ] && case $flat in *'"daemon":"running"'*) ;; *) return 1 ;; esac &&
        case $flat in *'"cluster":{'*) ;; *) return 1 ;; esac &&
        case $flat in *'"initialised":true'*) ;; *) return 1 ;; esac &&
        case $flat in *'"error":null'*) ;; *) return 1 ;; esac &&
        case $flat in *"\"name\":\"$(hostname)\""*) ;; *) return 1 ;; esac
}
machines() {
    local rc=0
    nca machines --json >machines.json 2>machines.err || rc=$?
    echo "exit $rc $(head -1 machines.err)"
    [ $rc = 0 ] && grep -q "$own:" machines.json
}
alloc() { local n; n=$(docker ps --filter label=nca.alloc -q | wc -l); echo "$n containers labelled nca.alloc"; [ "$n" = 0 ]; }

within "systemctl is-active nca prints active" active
within "systemctl is-enabled nca prints enabled" enabled
within "the unit file contains Restart=always" restart_always
within "/etc/nca/config.json exists" p_config
within "/var/lib/nca exists" p_data
within "/run/nca exists" p_run
within "/run/nca/nca.sock exists" p_sock
within "nca status --json reports daemon running and a cluster" status_json
within "nca machines lists this machine" machines
within "docker ps --filter label=nca.alloc lists 0" alloc
echo "all items read by T0+$(since) s"
echo "uptime after: $(uptime)"

echo "-- nca status --json"; cat status.json 2>/dev/null | redact; echo
echo "-- nca machines --json"; cat machines.json 2>/dev/null | redact; echo
echo "-- nca machines"; nca machines 2>&1 | redact
echo "-- nca cluster status"; nca cluster status 2>&1 | redact
echo "-- unit file"; cat /etc/systemd/system/nca.service 2>/dev/null || echo "(no unit file)"
echo "-- containers (all)"; docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'
echo "docker ps --filter label=nca.alloc:"; docker ps --filter label=nca.alloc
echo "-- enabled at boot (no reboot on a runner)"
systemctl show -p UnitFileState -p WantedBy nca 2>&1
ls -l /etc/systemd/system/multi-user.target.wants/nca.service 2>&1
echo "-- what is there now"
for p in /var/lib/nca /etc/nca /run/nca /etc/systemd/system/nca.service; do
    [ -e "$p" ] && echo "$p: exists" || echo "$p: does not exist"
done
echo "nca processes: $(pgrep -x nca | wc -l)"
echo "unit: $(systemctl is-active nca) / $(systemctl is-enabled nca 2>&1)"
echo "-- journal of the unit, warnings and errors (first 20)"
journalctl -u nca --no-pager -o cat 2>/dev/null | grep -E 'WARN|ERROR' | redact | cut -c1-300 | head -20
exit 0
