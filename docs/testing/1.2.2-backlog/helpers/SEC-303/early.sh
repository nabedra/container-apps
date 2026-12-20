#!/bin/sh
# Entry point of every probe pod (SEC-303): from the first instruction of the container, try the
# metadata address in a tight loop with busybox nc for 1.5 s (times from /proc/uptime, 10 ms), then
# hand over to probe.py. The line format is {"early":1,"role","up0","up1","res"}; up0/up1 are
# hundredths of a second of the machine's uptime before and after the attempt.
now() { awk '{print int($1*100)}' /proc/uptime; }
role=$1
s=$(now)
while [ $(( $(now) - s )) -lt 150 ]; do
  a=$(now)
  out=$(printf 'GET /latest/meta-data/ HTTP/1.0\r\nHost: x\r\nX-Probe-Role: %s-early\r\nX-Probe-Pod: %s\r\n\r\n' "$role" "$(hostname)" | nc -w 1 169.254.169.254 80 2>&1)
  b=$(now)
  case "$out" in *sec303-sentinel-*) r=sentinel;; *) r=none;; esac
  echo "{\"early\":1,\"role\":\"$role\",\"pod\":\"$(hostname)\",\"up0\":$a,\"up1\":$b,\"res\":\"$r\"}"
done
exec python3 -u /probe.py "$@"
