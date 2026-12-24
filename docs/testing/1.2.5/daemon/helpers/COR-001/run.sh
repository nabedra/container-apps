#!/usr/bin/env bash
# COR-001 on 1.2.5 (see EXPECTED.md). Three bare machines of the shared fixture: A ("only Docker"),
# B (the image as it is), C (the control build). It records; it decides nothing.
# Usage: run.sh BINARY CONTROL_BINARY OUTDIR      (from a script file, `bash -l`)
set -uo pipefail
[ $# = 3 ] || { sed -n 2,4p "$0"; exit 2; }
BIN=$(realpath "$1") CONTROL=$(realpath "$2")
mkdir -p "$3"
OUT=$(realpath "$3")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$HERE/../shared
export FIX_PREFIX=nca-o1 FIX_SUBNET=172.31.162 PYTHONDONTWRITEBYTECODE=1
cl() { bash "$S/cluster.sh" "$@"; }
mx() { local m=$1; shift; timeout "${T:-300}" docker exec -i "$FIX_PREFIX-$m" "$@"; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
note() { echo "$(date -u +%H:%M:%SZ) $* | $(uptime)" | tee -a "$OUT/times.txt"; }

quiet_load() { # label: load below 8, checked every 30 s up to 30 minutes
    local i
    ~/nca127/bin/quiet wait
    for i in $(seq 60); do
        awk '{ exit !($1 < 8) }' /proc/loadavg && { note "$1: load below 8"; return 0; }
        sleep 30
        ~/nca127/bin/quiet wait
    done
    note "$1: load NOT below 8 after 30 minutes, running anyway"
}

~/nca127/bin/quiet wait
for i in $(seq 30); do
    n=$(~/nca127/bin/clusters)
    note "clusters up: $n"
    [ "$n" -lt 9 ] && break
    sleep 60
done

note "bring-up starts"
sha256sum "$BIN" "$CONTROL" | tee "$OUT/binaries.sha256"
cl machines 3 --binary "$BIN" 2>&1 | redact | tee "$OUT/bringup.log"
docker ps --format '{{.Names}}' | grep -qx "$FIX_PREFIX-m3" || { echo "bring-up failed"; exit 1; }
docker cp "$CONTROL" "$FIX_PREFIX-m3:/usr/local/bin/nca"
{
    echo '$ dpkg --purge wireguard-tools tcpdump sqlite3 curl'
    mx m1 dpkg --purge wireguard-tools tcpdump sqlite3 curl </dev/null
    echo "exit $?"
} 2>&1 | tee "$OUT/A-purge.log"

host() { # LETTER mN
    docker cp "$HERE/inhost.sh" "$FIX_PREFIX-$2:/root/inhost.sh"
    quiet_load "host $1"
    note "host $1 ($2) starts"
    T=600 mx "$2" bash /root/inhost.sh </dev/null 2>&1 | redact | tee "$OUT/$1.log"
    note "host $1 ($2) ends"
}

reboot_check() { # LETTER mN
    local m=$2
    {
        echo "== 60 s and more after nca setup: containers"
        sleep 45
        mx "$m" docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}' </dev/null
        echo "nca.alloc: $(mx "$m" docker ps --filter label=nca.alloc -q </dev/null | wc -l)"
        if [ "$1" = B ]; then
            echo "== kill -9 of the daemon"
            old=$(mx "$m" systemctl show -p MainPID --value nca </dev/null)
            mx "$m" kill -9 "$old" </dev/null
            begin=$SECONDS new=0
            while [ $((SECONDS - begin)) -lt 30 ]; do
                new=$(mx "$m" systemctl show -p MainPID --value nca </dev/null)
                [ "$new" != 0 ] && [ "$new" != "$old" ] && mx "$m" test -S /run/nca/nca.sock </dev/null && break
                sleep 1
            done
            echo "PID $old -> $new after $((SECONDS - begin)) s; is-active $(mx "$m" systemctl is-active nca </dev/null); NRestarts $(mx "$m" systemctl show -p NRestarts --value nca </dev/null)"
        fi
        echo "== the machine is stopped and started again (systemd boots anew)"
        cl stop "$m"
        cl start "$m"
        echo "booted: PID 1 up $(mx "$m" sh -c 'ps -o etimes= -p 1' </dev/null) s"
        v=""
        for i in $(seq 30); do
            v=$(mx "$m" systemctl is-active nca </dev/null)
            [ "$v" = active ] && mx "$m" nca cluster status </dev/null >/dev/null 2>&1 && break
            sleep 2
        done
        echo "after boot: is-active '$v', is-enabled '$(mx "$m" systemctl is-enabled nca </dev/null 2>&1)', nca processes $(mx "$m" pgrep -x nca </dev/null | wc -l)"
        echo '$ nca cluster status'
        mx "$m" nca cluster status </dev/null 2>&1
        echo "exit $?"
    } 2>&1 | redact | tee "$OUT/$1-boot.log"
}

host A m1
host B m2
reboot_check B m2
host C m3
reboot_check C m3
note "parts done"
