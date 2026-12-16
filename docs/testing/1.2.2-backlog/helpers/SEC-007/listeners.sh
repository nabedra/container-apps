#!/usr/bin/env bash
# SEC-007: runs INSIDE a machine container (script on stdin). Lists every TCP listener and sends two
# plain HTTP requests (an admin route and a peer route) to each, on every address the listener is
# reachable at (loopback and the advertise address for a wildcard bind).
# Usage: bash -s -- ADVERTISE_IP < listeners.sh
adv=$1
echo "== ss -ltnp"
ss -ltnp
echo "== probes"
probe() { # host port path
    timeout 6 bash -c '
        exec 3<>/dev/tcp/$0/$1 || exit 9
        printf "GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" "$2" "$0" >&3
        timeout 3 head -c 600 <&3 2>/dev/null
    ' "$1" "$2" "$3" </dev/null 2>/dev/null | tr -d '\000'
}
mapfile -t locals < <(ss -ltnH | awk '{print $4}' | sort -u)
for la in "${locals[@]}"; do
    port=${la##*:}
    addr=${la%:*}
    addr=${addr#[}
    addr=${addr%]}
    case $addr in
    '*' | 0.0.0.0 | ::) hosts="127.0.0.1 $adv" ;;
    *) hosts=$addr ;;
    esac
    for h in $hosts; do
        for path in /v3/machines /peer/v1/ping; do
            resp=$(probe "$h" "$port" "$path")
            n=${#resp}
            first=$(printf '%s' "$resp" | head -n 1 | tr -c '[:print:]' '.' | cut -c1-120)
            all=$(printf '%s' "$resp" | tr '\r\n' '  ' | tr -c '[:print:]' '.' | cut -c1-300)
            printf 'PROBE %s:%s %s bytes=%s first=[%s] all=[%s]\n' "$h" "$port" "$path" "$n" "$first" "$all"
        done
    done
done
