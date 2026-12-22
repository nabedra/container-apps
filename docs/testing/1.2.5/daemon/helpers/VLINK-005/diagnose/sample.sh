#!/usr/bin/env bash
# Runs inside a worker machine (m4, m5). Once a second, one JSON line for each running container of the
# machine (the pods and the proxy's two): the CPU and memory counters of its cgroup, its processes, the
# listen queue overflows of its network namespace; and one line for the machine itself. The proxy's hosts
# file (its list of pods) is written each time it changed. It reads files from the machine's side, so it
# runs nothing inside a pod's cgroup.
#   sample.sh OUTFILE
out=$1
hosts=/var/lib/nca/caddy/upstreams/hosts
declare -A cg pid what
last_hosts=
n=0

refresh() {
    local id name alloc op path
    what=()
    while IFS='|' read -r id name alloc op; do
        [ -n "$id" ] || continue
        if [ -z "${cg[$id]:-}" ]; then
            path=$(find /sys/fs/cgroup -type d -name "*$id*" -print -quit)
            cg[$id]=$path
            pid[$id]=$(docker inspect -f '{{.State.Pid}}' "$id")
        fi
        what[$id]=${alloc:-$name}
    done < <(docker ps --no-trunc --format '{{.ID}}|{{.Names}}|{{.Label "nca.alloc"}}|{{.Label "nca.op"}}')
}

# netstat PID -> "overflows drops" of TcpExt in that process's network namespace
netstat_of() {
    local -a names values
    local i line first= o=null d=null
    while read -r line; do
        case $line in
        TcpExt:*)
            if [ -z "$first" ]; then read -r -a names <<<"$line"; first=1; else
                read -r -a values <<<"$line"
                for i in "${!names[@]}"; do
                    [ "${names[$i]}" != ListenOverflows ] || o=${values[$i]}
                    [ "${names[$i]}" != ListenDrops ] || d=${values[$i]}
                done
                break
            fi
            ;;
        esac
    done <"/proc/$1/net/netstat"
    echo "$o $d"
}

value_of() { # FILE -> first line, or null
    local v=null
    [ ! -r "$1" ] || read -r v <"$1"
    echo "$v"
}

while :; do
    [ $((n % 5)) != 0 ] || refresh
    n=$((n + 1))
    t=$EPOCHREALTIME
    for id in "${!what[@]}"; do
        d=${cg[$id]}
        [ -d "$d" ] || continue
        usage=null periods=null throttled=null throttled_usec=null psi=null
        while read -r k v; do
            case $k in
            usage_usec) usage=$v ;;
            nr_periods) periods=$v ;;
            nr_throttled) throttled=$v ;;
            throttled_usec) throttled_usec=$v ;;
            esac
        done <"$d/cpu.stat"
        if [ -r "$d/cpu.pressure" ]; then
            read -r _ _ _ _ total <"$d/cpu.pressure"
            psi=${total#total=}
        fi
        read -r overflows drops <<<"$(netstat_of "${pid[$id]}" 2>/dev/null)"
        printf '{"t": %s, "c": "%s", "id": "%s", "usage_usec": %s, "nr_periods": %s, "nr_throttled": %s, "throttled_usec": %s, "cpu_some_usec": %s, "memory": %s, "pids": %s, "listen_overflows": %s, "listen_drops": %s}\n' \
            "$t" "${what[$id]}" "${id:0:12}" "$usage" "$periods" "$throttled" "$throttled_usec" "$psi" \
            "$(value_of "$d/memory.current")" "$(value_of "$d/pids.current")" "${overflows:-null}" "${drops:-null}" >>"$out"
    done
    read -r overflows drops <<<"$(netstat_of 1)"
    read -r load _ </proc/loadavg
    printf '{"t": %s, "c": "machine", "load1": %s, "conntrack": %s, "listen_overflows": %s, "listen_drops": %s}\n' \
        "$t" "$load" "$(value_of /proc/sys/net/netfilter/nf_conntrack_count)" "${overflows:-null}" "${drops:-null}" >>"$out"
    if [ -r "$hosts" ]; then
        now=$(<"$hosts")
        if [ "$now" != "$last_hosts" ]; then
            last_hosts=$now
            flat=${now//$'\t'/ }
            printf '{"t": %s, "c": "hosts", "file": "%s"}\n' "$t" "${flat//$'\n'/\\n}" >>"$out"
        fi
    fi
    sleep 1
done
