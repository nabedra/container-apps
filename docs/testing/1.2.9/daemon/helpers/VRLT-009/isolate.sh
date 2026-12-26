#!/usr/bin/env bash
# Runs only on the two test hosts selected for the fault. The separate timer
# unit independently removes the dedicated table even if the script dies.
set -euo pipefail
start=$1
finish=$2
log=/run/vrlt009-isolation-$start.log
while [ "$(date +%s)" -lt "$start" ]; do sleep .1; done
nft -f - <<'RULES'
table inet vrlt009_cut {
  chain incoming { type filter hook input priority -310; policy accept; iifname != "lo" counter drop; }
  chain outgoing { type filter hook output priority -310; policy accept; oifname != "lo" counter drop; }
  chain traffic { type filter hook forward priority -310; policy accept; counter drop; }
}
RULES
date +%s.%N > "$log"
while [ "$(date +%s)" -lt "$finish" ]; do
  if curl -sS --connect-timeout 2 --max-time 3 https://ssm.us-east-1.amazonaws.com/ >/dev/null 2>&1; then
    echo unexpected-outbound-success >> "$log"
  else
    echo "$(date +%s) outbound-blocked" >> "$log"
  fi
  sleep 7
 done
nft -j list table inet vrlt009_cut >> "$log"
nft delete table inet vrlt009_cut
date +%s.%N >> "$log"
