#!/usr/bin/env bash
# SEC-001: the socket inventory of one machine. Runs INSIDE the machine container (script on stdin):
#   docker exec -i <prefix>-m1 bash -s -- STATE < inventory.sh > inv-m1.txt
# The machine container sees every process of the machine, so it can enter every network namespace
# of the machine (the machine's own, the namespace of each container of the inner Docker, and any
# other namespace a process holds) and run `ss` in it. Output lines, read by inv.py:
#   META k=v ...        NS <inode> <root|container:NAME|other:COMM> pid=N     HOSTNET <container in the root ns>
#   SSA <inode> <ss -H -lntup row>   SSU <inode> <ss -H -lnup row>   SSW <inode> <ss -H -anwp row (raw)>
#   SSP <inode> <ss -H -a -0 -p row (packet)>   ADDR <iface> <cidr>   LINK <ip -d -o link>   WG <wg show all listen-port>
#   DOCKER <name> <image> net=.. pb=<HostConfig.PortBindings> np=<NetworkSettings.Ports> state=..   PS <process>
#   RAW <file of /proc/net>   UNIX <ss -lnxp row of the root ns>
state=${1:-?}
echo "META state=$state host=$(hostname) date=$(date -u +%FT%TZ) load=$(cut -d' ' -f1-3 /proc/loadavg | tr ' ' ,) kernel=$(uname -r)"
root=$(readlink /proc/1/ns/net)
declare -A pidof label
pidof[$root]=1
label[$root]=root
if docker info >/dev/null 2>&1; then
    while read -r id name; do
        p=$(docker inspect -f '{{.State.Pid}}' "$id" 2>/dev/null)
        [ "${p:-0}" -gt 0 ] 2>/dev/null || continue
        ino=$(readlink "/proc/$p/ns/net" 2>/dev/null) || continue
        if [ "$ino" = "$root" ]; then
            echo "HOSTNET $name"
        else
            pidof[$ino]=$p
            label[$ino]="container:$name"
        fi
    done < <(docker ps --format '{{.ID}} {{.Names}}')
    docker ps -a --format '{{.ID}}' | while read -r id; do
        docker inspect -f 'DOCKER {{.Name}} {{.Config.Image}} net={{.HostConfig.NetworkMode}} pb={{json .HostConfig.PortBindings}} np={{json .NetworkSettings.Ports}} state={{.State.Status}}' "$id" 2>/dev/null
    done
fi
for d in /proc/[0-9]*; do
    ino=$(readlink "$d/ns/net" 2>/dev/null) || continue
    if [ -z "${pidof[$ino]:-}" ]; then
        pidof[$ino]=${d#/proc/}
        label[$ino]="other:$(cut -c1-15 "$d/comm" 2>/dev/null)"
    fi
done
for ino in "${!pidof[@]}"; do
    p=${pidof[$ino]}
    echo "NS $ino ${label[$ino]} pid=$p"
    nsenter -t "$p" -n ss -H -lntup 2>&1 | sed "s/^/SSA $ino /"
    nsenter -t "$p" -n ss -H -lnup 2>&1 | sed "s/^/SSU $ino /"
    nsenter -t "$p" -n ss -H -anwp 2>&1 | sed "s/^/SSW $ino /"
    nsenter -t "$p" -n ss -H -a -0 -p 2>&1 | sed "s/^/SSP $ino /"
done
ip -o -4 addr show | awk '{print "ADDR", $2, $4}'
ip -d -o link show | sed 's/^/LINK /'
wg show all listen-port 2>&1 | sed 's/^/WG /'
ps -eo pid,args --no-headers | grep -E 'dockerd|containerd|caddy|coredns|[ /]nca( |$)' | grep -v grep | cut -c1-200 | sed 's/^ */PS /'
ss -H -lnxp 2>&1 | sed 's/^/UNIX /'
for f in raw raw6 packet udplite; do
    [ -r "/proc/net/$f" ] && echo "RAW $f rows=$(($(wc -l < /proc/net/$f) - 1))"
done
