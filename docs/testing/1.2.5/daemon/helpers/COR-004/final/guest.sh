#!/usr/bin/env bash
# Runs as root on a disposable machine (a GitHub-hosted runner, or a fixture machine container on it):
#   guest.sh break ITEM | restore ITEM | state ITEM | snap [left]
# ITEM: wireguard br_netfilter nf_tables (the runner only) docker_stopped docker_api
# `state` prints "present" or "missing: <what the probe said>".
set -u
export LC_ALL=C
BLOCK=/etc/modprobe.d/cor004-block.conf
SOCK=/run/docker.sock
REAL=/run/docker-real.sock
KNOB=/proc/sys/net/bridge/bridge-nf-call-iptables
HERE=$(cd "$(dirname "$0")" && pwd)

module_item() {
    case $1 in wireguard | br_netfilter | nf_tables) return 0 ;; esac
    return 1
}
# A kernel module is only ever removed on a disposable GitHub-hosted runner itself: run.sh passes
# COR004_RUNNER=1 there, and a container shares its host's kernel.
own_kernel_only() {
    [ "${COR004_RUNNER:-}" = 1 ] && [ -d /home/runner ] && [ ! -e /.dockerenv ] &&
        ! systemd-detect-virt --container --quiet && return 0
    echo "guest.sh: refusing to touch a kernel module outside a GitHub-hosted runner" >&2
    exit 2
}
wait_docker() {
    for _ in $(seq 60); do timeout 10 docker info >/dev/null 2>&1 && return 0; sleep 1; done
    return 1
}
unload_nf() {
    nft flush ruleset 2>/dev/null
    for _ in 1 2 3 4 5 6; do
        for m in $(lsmod | awk 'NR > 1 { print $1 }' | grep -E '^(nft_|nf_tables|nf_nat|nf_conntrack|nf_defrag|nf_reject|nf_log|nfnetlink|xt_|x_tables|ip_tables|ip6_tables|iptable_|ip6table_|nf_socket|nf_tproxy|libcrc32c|nf_dup)'); do
            rmmod "$m" 2>/dev/null
        done
        grep -q '^nf_tables ' /proc/modules || return 0
    done
    return 1
}
api_version() {
    timeout 10 curl -s --unix-socket "$SOCK" -i http://localhost/_ping |
        sed -n 's/^[Aa]pi-[Vv]ersion: *//p' | tr -d '\r'
}

state() {
    local why rc v
    case $1 in
    wireguard)
        ip link del cor004probe 2>/dev/null
        why=$(ip link add dev cor004probe type wireguard 2>&1); rc=$?
        ip link del cor004probe 2>/dev/null
        ;;
    br_netfilter)
        why=$([ -e $KNOB ] || modprobe br_netfilter 2>&1)
        [ -e $KNOB ]; rc=$?
        why="$KNOB absent; $why"
        ;;
    nf_tables)
        why=$(printf 'table inet cor004_check { chain forward { type filter hook forward priority 0; }; }\n' |
            nft --check -f - 2>&1); rc=$?
        ;;
    docker_stopped) why=$(timeout 10 docker info 2>&1 >/dev/null); rc=$? ;;
    docker_api)
        v=$(api_version); why="Api-Version of $SOCK is $v"
        [ -n "$v" ] && [ "${v#1.}" -ge 42 ]; rc=$?
        ;;
    esac
    if [ "$rc" = 0 ]; then echo present; else echo "missing: $(echo "$why" | tr '\n' ' ' | head -c 250)"; fi
}

break_item() {
    if module_item "$1"; then own_kernel_only; fi
    case $1 in
    wireguard | br_netfilter)
        echo "loaded before: $(grep -c "^$1 " /proc/modules)"
        echo "install $1 /bin/false" >$BLOCK
        grep -q "^$1 " /proc/modules && rmmod "$1"
        echo "loaded after: $(grep -c "^$1 " /proc/modules); $(cat $BLOCK)"
        ;;
    nf_tables)
        python3 - <<'EOF'
import json, pathlib
p = pathlib.Path("/etc/docker/daemon.json")
c = json.loads(p.read_text()) if p.exists() else {}
c.update({"iptables": False, "ip6tables": False})
p.write_text(json.dumps(c) + "\n")
EOF
        systemctl restart docker; wait_docker
        echo "loaded before: $(grep -c '^nf_tables ' /proc/modules)"
        echo "install nf_tables /bin/false" >$BLOCK
        unload_nf || { echo "nf_tables could not be unloaded; rmmod: $(rmmod nf_tables 2>&1)"; lsmod | grep -E '^(nf|xt|ip)'; nft list ruleset | head -60; }
        echo "loaded after: $(grep -c '^nf_tables ' /proc/modules); $(cat $BLOCK); daemon.json: $(cat /etc/docker/daemon.json)"
        ;;
    docker_stopped) systemctl stop docker.service docker.socket ;;
    docker_api)
        mv $SOCK $REAL
        systemd-run --quiet --unit=cor004-apiproxy perl "$HERE/apiproxy.pl" $SOCK $REAL
        for _ in $(seq 20); do [ -S $SOCK ] && break; sleep 0.5; done
        echo "proxy: $(systemctl is-active cor004-apiproxy), Api-Version $(api_version)"
        ;;
    esac
}

restore_item() {
    if module_item "$1"; then own_kernel_only; fi
    case $1 in
    wireguard | br_netfilter | nf_tables) rm -f $BLOCK; modprobe "$1"; echo "loaded: $(grep -c "^$1 " /proc/modules)" ;;
    # reset-failed: the check's own stops and starts can use up systemd's start limit of Docker.
    docker_stopped) systemctl reset-failed docker.service docker.socket 2>/dev/null; systemctl start docker.socket docker.service; wait_docker; echo "docker $?" ;;
    docker_api)
        systemctl stop cor004-apiproxy
        rm -f $SOCK
        mv $REAL $SOCK
        echo "Api-Version $(api_version)"
        ;;
    esac
}

snap() {
    echo "## nca paths"
    if [ "${1:-}" = left ]; then
        find /etc/nca /var/lib/nca /run/nca /etc/systemd/system/nca* /etc/systemd/system/*.wants/nca* 2>/dev/null |
            grep -v 'local\.db' | sort
    else
        find /etc/nca /var/lib/nca /run/nca /etc/systemd/system/nca* /etc/systemd/system/*.wants/nca* 2>/dev/null | sort
    fi
    echo "## unit files"
    systemctl list-unit-files 'nca*' --no-legend 2>/dev/null
    echo "## files"
    find /etc /usr/local /root -xdev -printf '%p %y %s %T@\n' 2>/dev/null | sort
    echo "## links"
    ip -o link | awk -F': ' '{ print $2 }' | sed 's/@.*//' | grep -v '^veth' | sort
    echo "## nft"
    nft list tables 2>&1 | sort
    echo "## docker"
    # Behind the proxy the real socket still shows what is there.
    [ -S $REAL ] && export DOCKER_HOST=unix://$REAL
    timeout 10 docker ps -a --format '{{.Names}}' 2>&1 | sort
    timeout 10 docker network ls --format '{{.Name}}' 2>&1 | sort
}

case $1 in
break) break_item "$2" ;;
restore) restore_item "$2" ;;
state) state "$2" ;;
snap) snap "${2:-}" ;;
*) echo "usage: guest.sh break|restore|state ITEM | snap [left]" >&2; exit 2 ;;
esac
