#!/bin/bash
# SEC-045, runs inside a machine: legacy_loop.sh SECONDS DEV LOCAL OWN PEERS
# For SECONDS seconds, every 0.3 s: when the legacy VXLAN device DEV is missing, builds it again (split routes) and logs
# "<epoch> create" to /tmp/legacy_loop.log. Stands for an older version that keeps putting its overlay back.
export LC_ALL=C
secs=$1; dev=$2; local=$3; own=$4; peers=$5
: > /tmp/legacy_loop.log
n=$(awk -v s="$secs" 'BEGIN{printf "%d", s/0.3}')
for ((k=0; k<n; k++)); do
  if ! ip link show "$dev" >/dev/null 2>&1; then
    echo "$EPOCHREALTIME create" >> /tmp/legacy_loop.log
    bash /tmp/legacy_up.sh "$dev" "$local" "$own" "$peers" split
  fi
  sleep 0.3
done
echo "$EPOCHREALTIME end" >> /tmp/legacy_loop.log
