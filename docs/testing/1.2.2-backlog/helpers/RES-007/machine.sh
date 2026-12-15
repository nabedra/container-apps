#!/usr/bin/env bash
# RES-007, machine side. Runs inside one machine container (host network namespace of the machine):
#   docker exec -i <machine> bash -c "$(cat machine.sh)" machine.sh MODE
# MODE dump  one full dump of every item the record lists (stdout), plus the machine's containers, addresses and links
#      poll  the network items once per second until /tmp/res007.stop exists (stdout)
#      ps    the machine's labelled containers once per second until /tmp/res007.stop exists (stdout)
# Every section starts with "@@NAME <epoch seconds with nanoseconds>" from the machine's clock, which is the
# laptop's clock (the machines are containers of one kernel). Needs bash, nft, ip, bridge, wg, curl, od, dd, timeout.
mode=${1:-dump}
exec </dev/null
NAMES="ra.internal 0.ra.internal 1.ra.internal 2.ra.internal rb.internal"
HOSTHDR="res007.test"

now() { date +%s.%N; }

gateway() { # the machine's pod-bridge gateway, where the daemon's resolver listens
    local line
    line=$(ip -4 -br addr show dev nca0 2>/dev/null)
    set -- $line
    echo "${3%/*}"
}

esc_for() { # printf format of a DNS A query for NAME
    local name=$1 out='\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00' label
    local IFS=.
    for label in $name; do
        out+=$(printf '\\x%02x' "${#label}")
        out+=$(printf '%s' "$label" | od -An -v -tx1 | sed 's/ /\\x/g' | tr -d '\n')
    done
    out+='\x00\x00\x01\x00\x01'
    printf '%s' "$out"
}

declare -A ESC
for n in $NAMES; do ESC[$n]=$(esc_for "$n"); done

dnsq() { # ESC SERVER: the raw answer as hex, NOANSWER when none within 0.8 s
    local esc=$1 srv=$2 hex
    if ! exec 3<>"/dev/udp/$srv/53" 2>/dev/null; then echo NOSOCKET; return; fi
    printf "$esc" >&3
    hex=$(timeout 0.8 dd bs=2048 count=1 <&3 2>/dev/null | od -An -v -tx1 | tr -d ' \n')
    exec 3>&-
    echo "${hex:-NOANSWER}"
}

dump_net() {
    local gw n cfg
    gw=$(gateway)
    echo "@@GW $(now) $gw"
    for n in $NAMES; do echo "@@DNS $(now) $n $(dnsq "${ESC[$n]}" "$gw")"; done
    echo "@@NFT $(now)"; nft list ruleset 2>&1
    echo "@@ROUTE $(now)"; ip -4 route show 2>&1
    echo "@@NEIGH $(now)"; ip -4 neigh show 2>&1
    echo "@@FDB $(now)"; bridge fdb show 2>&1
    echo "@@WG $(now)"; wg show nca-wg allowed-ips 2>&1
    echo "@@WGEP $(now)"; wg show nca-wg endpoints 2>&1
    echo "@@PROXY $(now)"
    if cfg=$(curl -sf -m 2 http://127.0.0.1:2019/config/ 2>/dev/null); then echo "$cfg"; else echo NOPROXY; fi
    echo "@@HTTP $(now) $(curl -s -m 2 -o /dev/null -w '%{http_code}' -H "Host: $HOSTHDR" http://127.0.0.1/ 2>/dev/null)"
    echo "@@END $(now)"
}

dump_ps() {
    echo "@@PS $(now)"
    docker ps -a --no-trunc --filter label=nca.alloc --format '{{.ID}} {{.State}} {{.Label "nca.alloc"}}' 2>&1
    echo "@@END $(now)"
}

paced() { # run "$@" once per second until the stop file exists
    local seq=0 start ns wait_ns
    rm -f /tmp/res007.stop
    while [ ! -e /tmp/res007.stop ]; do
        start=$(date +%s%N)
        echo "@@SAMPLE $((++seq)) $(now)"
        "$@"
        ns=$(date +%s%N)
        wait_ns=$((1000000000 - (ns - start)))
        if ((wait_ns > 0)); then sleep "$(printf '%d.%09d' $((wait_ns / 1000000000)) $((wait_ns % 1000000000)))"; fi
    done
}

case $mode in
    dump)
        echo "@@HOST $(now) $(hostname)"
        echo "@@UPTIME"; cat /proc/loadavg
        echo "@@IPADDR $(now)"; ip -br addr show 2>&1
        echo "@@LINK $(now)"; ip -br link show 2>&1
        dump_net
        echo "@@HOSTSFILE $(now)"; cat /var/lib/nca/caddy/upstreams/hosts 2>&1
        dump_ps
        echo "@@PODNET $(now)"
        for id in $(docker ps -a --no-trunc --filter label=nca.alloc --format '{{.ID}}'); do
            docker inspect -f '{{.Id}} {{index .Config.Labels "nca.alloc"}} {{range .NetworkSettings.Networks}}{{.MacAddress}} {{.IPAddress}} {{end}}' "$id" 2>&1
        done
        echo "@@END $(now)"
        ;;
    poll) paced dump_net ;;
    ps) paced dump_ps ;;
esac
