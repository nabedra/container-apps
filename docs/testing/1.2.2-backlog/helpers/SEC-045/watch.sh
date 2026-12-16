#!/bin/bash
# SEC-045, runs inside a machine: prints "<epoch> <state>" at the start and at every change of what the daemon repairs on the
# WireGuard device: the allowed-ips of the peers (with the keys: the driver reduces them and never stores them), the routes of the
# device and its link line. Three commands per round, no pipes and no sleep process, and a 20 ms wait, so that the time of a
# change is known to a few tens of milliseconds. Newlines are written as "@".
export LC_ALL=C
exec 9<> <(:)
prev=""
while :; do
  a=$(wg show nca-wg allowed-ips 2>&1)
  r=$(ip -o -4 route show dev nca-wg 2>&1)
  l=$(ip -o link show nca-wg 2>&1)
  cur="$a|$r|$l"
  if [ "$cur" != "$prev" ]; then echo "$EPOCHREALTIME ${cur//$'\n'/@}"; prev=$cur; fi
  read -t 0.02 -u 9
done
