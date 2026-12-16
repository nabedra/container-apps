#!/bin/bash
# SEC-045, runs inside a machine: prints "<epoch> <state>" at the start and at every change of what the daemon repairs on
# the WireGuard device: the allowed-ips of the peers (no keys), the routes of the device and its link flags.
export LC_ALL=C
prev=""
while :; do
  a=$(wg show nca-wg allowed-ips 2>&1 | cut -f2 | sort | tr '\n' ';')
  r=$(ip -o -4 route show dev nca-wg 2>&1 | cut -d' ' -f1 | sort | tr '\n' ';')
  l=$(ip -o link show nca-wg 2>&1 | grep -o '<[^>]*>' | head -1)
  cur="$a|$r|$l"
  if [ "$cur" != "$prev" ]; then echo "$EPOCHREALTIME $cur"; prev=$cur; fi
  sleep 0.05
done
